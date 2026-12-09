"""Tests for scripts/notes_mcp.py. Standard library only; the only network used is a fake
MCP/OAuth server bound to 127.0.0.1 inside the test process."""

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "notes_mcp.py")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import notes_mcp as nm  # noqa: E402

NEGOTIATED_PROTOCOL = "2025-03-26"
SESSION_ID = "sess-abc123"


# --------------------------------------------------------------------------- fake server


class FakeState(object):
    def __init__(self):
        self.valid_tokens = {"at-valid"}
        self.requests = []  # every POST /mcp: dict(headers, body)
        self.writes = []  # vault_write arguments
        self.files = {}  # vault path -> note text that vault_read returns
        self.versions = {}  # vault path -> version token that vault_read returns
        self.read_error = None  # message that makes every vault_read fail
        self.reads = []  # vault paths that were read
        self.sse = False
        self.tool_error = False
        self.rpc_error = False
        self.http_status = None  # force this status on POST /mcp
        self.refresh_valid_token = True  # whether a refreshed token is accepted by /mcp
        self.expected_refresh = "rt-old"
        self.refresh_hits = []  # form dicts posted to /token for refresh_token
        self.exchange_hits = []
        self.register_hits = []
        self.auth_query = None
        self.bad_state = False
        self.issued = 0
        self.single_use_refresh = False


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    # helpers
    def _send(self, status, body=b"", ctype="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj, headers=None):
        self._send(status, json.dumps(obj).encode(), headers=headers)

    def _rpc(self, obj, headers=None):
        payload = json.dumps(obj)
        if self.server.state.sse:
            body = ("event: message\ndata: " + payload + "\n\n").encode()
            self._send(200, body, "text/event-stream", headers)
        else:
            self._send(200, payload.encode(), "application/json", headers)

    def _read(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    # routes
    def do_GET(self):
        st = self.server.state
        url = urllib.parse.urlparse(self.path)
        if url.path == "/.well-known/oauth-protected-resource/mcp":
            return self._json(
                200,
                {
                    "resource": self.base + "/mcp",
                    "authorization_servers": [self.base + "/"],
                },
            )
        if url.path == "/.well-known/oauth-authorization-server":
            return self._json(
                200,
                {
                    "issuer": self.base + "/",
                    "authorization_endpoint": self.base + "/idp/auth",
                    "token_endpoint": self.base + "/token",
                    "registration_endpoint": self.base + "/idp/register",
                    "scopes_supported": [],
                },
            )
        if url.path == "/idp/auth":
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            st.auth_query = q
            state = "wrong-state" if st.bad_state else q["state"]
            location = (
                q["redirect_uri"]
                + "?"
                + urllib.parse.urlencode({"code": "code-1", "state": state})
            )
            return self._send(302, b"", headers={"Location": location})
        self._send(404, b"{}")

    def do_POST(self):
        st = self.server.state
        raw = self._read()
        if self.path == "/mcp":
            return self._mcp(st, raw)
        if self.path == "/token":
            return self._token(st, raw)
        if self.path == "/idp/register":
            st.register_hits.append(json.loads(raw))
            return self._json(201, {"client_id": "cid-test"})
        self._send(404, b"{}")

    def _mcp(self, st, raw):
        msg = json.loads(raw)
        st.requests.append(
            {"headers": {k.lower(): v for k, v in self.headers.items()}, "body": msg}
        )
        if st.http_status:
            return self._send(st.http_status, b'{"error":"forced"}')
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in st.valid_tokens:
            return self._send(
                401,
                b'{"error":"Unauthorized"}',
                headers={"WWW-Authenticate": 'Bearer resource_metadata="x"'},
            )
        method = msg.get("method")
        if method == "initialize":
            return self._rpc(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "protocolVersion": NEGOTIATED_PROTOCOL,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": SESSION_ID},
            )
        if self.headers.get("Mcp-Session-Id") != SESSION_ID:
            return self._send(400, b'{"error":"missing session"}')
        if method == "notifications/initialized":
            return self._send(202, b"", "text/plain")
        if method == "tools/call":
            if self.headers.get("MCP-Protocol-Version") != NEGOTIATED_PROTOCOL:
                return self._send(400, b'{"error":"bad protocol version"}')
            if st.rpc_error:
                return self._rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32602, "message": "Unknown tool"},
                    }
                )
            params = msg["params"]
            if params["name"] == "vault_read":
                path = params["arguments"]["path"]
                st.reads.append(path)
                if st.read_error:
                    text, is_error = st.read_error, True
                elif path in st.files:
                    note = {"path": path, "content": st.files[path]}
                    if path in st.versions:
                        note["version"] = st.versions[path]
                    text, is_error = json.dumps(note), False
                else:
                    text, is_error = "File not found: " + path, True
                return self._rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": is_error,
                        },
                    }
                )
            if params["name"] == "vault_write" and not st.tool_error:
                st.writes.append(params["arguments"])
            text = "boom: write rejected" if st.tool_error else "written"
            return self._rpc(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": st.tool_error,
                    },
                }
            )
        self._send(400, b"{}")

    def _token(self, st, raw):
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
        if form.get("grant_type") == "refresh_token":
            st.refresh_hits.append(form)
            if form.get("refresh_token") != st.expected_refresh:
                return self._json(400, {"error": "invalid_grant"})
            if st.single_use_refresh:
                st.expected_refresh = "rt-new"
            st.issued += 1
            access = "at-new-%d" % st.issued
            if st.refresh_valid_token:
                st.valid_tokens.add(access)
            return self._json(
                200,
                {
                    "access_token": access,
                    "refresh_token": "rt-new",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if form.get("grant_type") == "authorization_code":
            st.exchange_hits.append(form)
            challenge = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(form.get("code_verifier", "").encode()).digest()
                )
                .rstrip(b"=")
                .decode()
            )
            if form.get("code") != "code-1" or challenge != (st.auth_query or {}).get(
                "code_challenge"
            ):
                return self._json(400, {"error": "invalid_grant"})
            st.valid_tokens.add("at-login")
            return self._json(
                200,
                {
                    "access_token": "at-login",
                    "refresh_token": "rt-login",
                    "expires_in": 1800,
                    "token_type": "Bearer",
                },
            )
        self._json(400, {"error": "unsupported_grant_type"})


class FakeServer(object):
    def __init__(self):
        self.state = FakeState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        self.httpd.state = self.state
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.mcp = self.base + "/mcp"
        self.token = self.base + "/token"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# --------------------------------------------------------------------------- shared fixture


MEMORY_TEXT = (
    "---\n"
    "name: sample-design-preferences\n"
    'description: "UI preferences: compact, 14px minimum"\n'
    "metadata: \n"
    "  node_type: memory\n"
    "  type: feedback\n"
    "  originSessionId: 99ca4ef9\n"
    "---\n"
    "\n"
    "Wants clean and compact UI.\n"
)

LINKED_STEM = "reference_api_key_signup_flow"
LINKED_NAME = "reference-api-key-signup-flow"
LINKED_TEXT = (
    "---\n"
    "name: reference-api-key-signup-flow\n"
    "description: How API keys are issued\n"
    "metadata:\n"
    "  type: reference\n"
    "---\n"
    "\n"
    "Related: [[feedback-sample-design-preferences]].\n"
)


# A stand-in for `claude -p`: a small Python script that records its call and answers from the
# environment, so that no test ever reaches the real CLI. Answer precedence: FAKE_CLAUDE_SEQ (a JSON
# list in a file, one entry per call), FAKE_CLAUDE_OUTPUT (verbatim), else a JSON summary derived
# from the memory text on stdin (first body line, [[wikilinks]]; FAKE_CLAUDE_LEAK_LINE as an extra
# paragraph when the memory text holds the marker @@leak@@). FAKE_CLAUDE_SLEEP delays the answer,
# FAKE_CLAUDE_EXIT makes it fail with that exit code. FAKE_CLAUDE_LOG gets one JSON line per call.
FAKE_CLAUDE_SOURCE = r"""#!%(python)s
import json, os, re, sys, time

args = sys.argv[1:]
stdin = sys.stdin.read()
started = time.time()
delay = float(os.environ.get("FAKE_CLAUDE_SLEEP") or 0)
if delay:
    time.sleep(delay)
log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"argv": args, "cwd": os.getcwd(), "child": os.environ.get("NOTES_SYNC_CHILD"),
                            "stdin": stdin, "t0": started, "t1": time.time()}) + "\n")
if os.environ.get("FAKE_CLAUDE_EXIT"):
    sys.stderr.write("fake claude failure\n")
    sys.exit(int(os.environ["FAKE_CLAUDE_EXIT"]))
seq = os.environ.get("FAKE_CLAUDE_SEQ")
if seq and os.path.exists(seq):
    with open(seq) as f:
        items = json.load(f)
    if items:
        with open(seq, "w") as f:
            json.dump(items[1:], f)
        sys.stdout.write(items[0])
        sys.exit(0)
if "FAKE_CLAUDE_OUTPUT" in os.environ:
    sys.stdout.write(os.environ["FAKE_CLAUDE_OUTPUT"])
    sys.exit(0)
m = re.search(r"<memory-file>\n(.*)\n</memory-file>", stdin, re.S)
text = m.group(1) if m else stdin
fm = re.match(r"---\n.*?\n---\n", text, re.S)
body = text[fm.end():] if fm else text
lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
first = re.sub(r"[^A-Za-z0-9 ]", "", lines[0])[:60] if lines else "kosong"
links = re.findall(r"\[\[[^\]\n]+\]\]", text)
out = "## Ringkasan\n\nCatatan: " + first + ".\n"
if links:
    out += "\n## Detail\n\nTerkait: " + ", ".join(links) + ".\n"
if "@@leak@@" in text and os.environ.get("FAKE_CLAUDE_LEAK_LINE"):
    out += "\n" + os.environ["FAKE_CLAUDE_LEAK_LINE"] + "\n"
sys.stdout.write(json.dumps({"summary": "Ringkasan " + first + ".", "body": out}))
"""


def install_fake_claude(directory):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "claude")
    with open(path, "w") as f:
        f.write(FAKE_CLAUDE_SOURCE % {"python": sys.executable})
    os.chmod(path, 0o755)
    return path


def isolate_account_terms(case):
    """Keep the account redaction independent of the machine: no env terms, a generic login name."""
    patcher = mock.patch("getpass.getuser", return_value="root")
    patcher.start()
    case.addCleanup(patcher.stop)
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    case.addCleanup(patcher.stop)
    os.environ.pop("NOTES_SYNC_REDACT_TERMS", None)


class EnvTestCase(unittest.TestCase):
    """Isolated HOME, config dir, state dir, fake server and fake claude for each test."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.state_dir = os.path.join(self.tmp, "state")
        self.fake_claude = install_fake_claude(os.path.join(self.tmp, "bin"))
        self.claude_log = os.path.join(self.tmp, "claude-calls.jsonl")
        self.cfg = os.path.join(self.home, ".clatest")
        self.proj = os.path.join(self.home, "work", "notes-skill")
        os.makedirs(self.proj)
        self.slug = nm._slugify(self.proj)
        self.mem_dir = os.path.join(self.cfg, "projects", self.slug, "memory")
        os.makedirs(self.mem_dir)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "NOTES_MCP_HOME": self.state_dir,
                "CLAUDE_CONFIG_DIR": self.cfg,
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
                "NOTES_SYNC_CLAUDE_BIN": self.fake_claude,
                "NOTES_SYNC_DEBOUNCE": "0",
                "FAKE_CLAUDE_LOG": self.claude_log,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (
            "NOTES_SYNC_MODEL",
            "NOTES_SYNC_CHILD",
            "FAKE_CLAUDE_OUTPUT",
            "FAKE_CLAUDE_SEQ",
            "FAKE_CLAUDE_SLEEP",
            "FAKE_CLAUDE_EXIT",
            "FAKE_CLAUDE_LEAK_LINE",
        ):
            os.environ.pop(name, None)
        # Without start_server() the endpoint is a closed loopback port, never a real server.
        os.environ["NOTES_MCP_URL"] = "http://127.0.0.1:1/mcp"
        isolate_account_terms(self)
        nm._SLUG_CACHE.clear()
        self.server = None

    def start_server(self):
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        os.environ["NOTES_MCP_URL"] = self.server.mcp
        return self.server

    def write_memory(
        self, name="sample-design-preferences.md", text=MEMORY_TEXT, sub=None
    ):
        d = self.mem_dir if sub is None else os.path.join(self.mem_dir, sub)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def write_token(
        self, access="at-valid", refresh="rt-old", expires_in=3600, endpoint=None
    ):
        nm.save_token(
            {
                "client_id": "cid-test",
                "access_token": access,
                "refresh_token": refresh,
                "expires_at": int(time.time()) + expires_in,
                "token_endpoint": endpoint
                or (self.server.token if self.server else "http://127.0.0.1:1/token"),
            }
        )

    def run_hook(self, payload, popen_side_effect=None):
        """Run the hook in-process. Popen is replaced by a mock (self.popen), so no worker starts."""
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(raw)), contextlib.redirect_stdout(
            out
        ), mock.patch("subprocess.Popen", side_effect=popen_side_effect) as popen:
            code = nm.main(["hook"])
        self.popen = popen
        return code, out.getvalue()

    def hook_payload(self, path, tool="Write", cwd=None):
        return {
            "session_id": "s1",
            "hook_event_name": "PostToolUse",
            "tool_name": tool,
            "tool_input": {"file_path": path},
            "cwd": self.proj if cwd is None else cwd,
        }

    def context_of(self, out):
        data = json.loads(out)
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        return data["hookSpecificOutput"]["additionalContext"]

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = nm.main(argv)
        except SystemExit as e:  # argparse errors
            code = e.code
        return code, out.getvalue(), err.getvalue()

    def wait_for(self, condition, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return condition()

    def claude_calls(self):
        """The calls the fake claude has seen so far."""
        try:
            with open(self.claude_log) as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []

    def run_worker(self, path, cwd=None):
        """Run the background worker in-process (no debounce wait); return what it wrote to sync.log."""
        argv = ["worker", path, "--cwd", self.proj if cwd is None else cwd]
        code, out, err = self.run_cli(argv)
        self.assertEqual((out, err), ("", ""))
        return self.sync_log()

    def sync_log(self):
        try:
            with open(os.path.join(self.state_dir, "sync.log")) as f:
                return f.read()
        except OSError:
            return ""

    def hook_then_worker(self, payload):
        """Run the hook with the worker spawn captured, then run that worker in-process.

        Returns (hook output, Popen mock, sync.log text).
        """
        code, out = self.run_hook(payload)
        popen = self.popen
        self.assertEqual(code, 0)
        self.assertEqual(popen.call_count, 1, out)
        argv = popen.call_args[0][0]
        self.assertEqual(argv[:3], [sys.executable, nm.SCRIPT_PATH, "worker"])
        code, wout, werr = self.run_cli(argv[2:])
        self.assertEqual((wout, werr), ("", ""))
        return out, popen, self.sync_log()


EXPECTED_VAULT = "Memory/Claude Code/Notes Skill/sample-design-preferences.md"
LINKED_VAULT = "Memory/Claude Code/Notes Skill/reference-api-key-signup-flow.md"


# --------------------------------------------------------------------------- path classification


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def test_project_memory(self):
        ref = nm.classify_memory_path(
            "/Users/alice/.cladb3/projects/-Users-alice-code-app/memory/feedback_x.md"
        )
        self.assertEqual(
            ref, nm.MemoryRef("project", "-Users-alice-code-app", "feedback_x.md")
        )

    def test_project_memory_default_config_dir(self):
        ref = nm.classify_memory_path(
            "/Users/alice/.claude/projects/-Users-alice-app/memory/a.md"
        )
        self.assertEqual(
            (ref.scope, ref.slug, ref.rel), ("project", "-Users-alice-app", "a.md")
        )

    def test_nested_project_memory(self):
        ref = nm.classify_memory_path(
            "/Users/alice/.claude/projects/-s/memory/sub/deep/x.md"
        )
        self.assertEqual(
            (ref.scope, ref.slug, ref.rel), ("project", "-s", "sub/deep/x.md")
        )

    def test_global_memory(self):
        ref = nm.classify_memory_path("/Users/alice/.claude/memory/foo.md")
        self.assertEqual(ref, nm.MemoryRef("global", None, "foo.md"))

    def test_nested_global_memory(self):
        ref = nm.classify_memory_path("/Users/alice/.cladb3/memory/area/foo.md")
        self.assertEqual((ref.scope, ref.rel), ("global", "area/foo.md"))

    def test_custom_config_dir_name_from_env(self):
        path = "/opt/team-config/memory/foo.md"
        self.assertIsNone(nm.classify_memory_path(path))
        os.environ["CLAUDE_CONFIG_DIR"] = "/opt/team-config/"
        self.assertEqual(nm.classify_memory_path(path).scope, "global")
        proj = "/opt/team-config/projects/-x/memory/a.md"
        self.assertEqual(nm.classify_memory_path(proj).scope, "project")

    def test_memory_index_is_skipped(self):
        self.assertIsNone(
            nm.classify_memory_path("/Users/alice/.claude/projects/-s/memory/MEMORY.md")
        )
        self.assertIsNone(
            nm.classify_memory_path("/Users/alice/.claude/memory/MEMORY.md")
        )
        self.assertIsNone(
            nm.classify_memory_path(
                "/Users/alice/.claude/projects/-s/memory/sub/MEMORY.md"
            )
        )

    def test_non_markdown_is_skipped(self):
        self.assertIsNone(
            nm.classify_memory_path("/Users/alice/.claude/projects/-s/memory/notes.txt")
        )
        self.assertIsNone(
            nm.classify_memory_path("/Users/alice/.claude/memory/data.json")
        )
        self.assertIsNone(
            nm.classify_memory_path("/Users/alice/.claude/memory/a.md.bak")
        )

    def test_unrelated_paths_are_skipped(self):
        for path in (
            "/tmp/x.txt",
            "/Users/alice/code/app/README.md",
            "/Users/alice/projects/app/memory/notes.md",  # same shape, but not under a Claude config dir
            "/Users/alice/.claude/projects/-s/notes.md",  # no memory directory
            "/Users/alice/.claude/CLAUDE.md",
            "/Users/alice/.claude/memory",  # the directory itself
            "/Users/alice/.claude/agent-memory/a.md",
            "relative/.claude/memory/a.md",
            "/Users/alice/.claude/memory/../settings.md",
            "",
            None,
        ):
            self.assertIsNone(nm.classify_memory_path(path), path)


# --------------------------------------------------------------------------- project naming


class ProjectNameTests(EnvTestCase):
    def test_from_cwd(self):
        self.assertEqual(
            nm.derive_project("/Users/x/Plugin Pro/notes-skill", None), "Notes Skill"
        )
        self.assertEqual(
            nm.derive_project("/Users/x/dev-squad-plugin", None), "Dev Squad Plugin"
        )
        self.assertEqual(nm.derive_project("/Users/x/my_cool app", None), "My Cool App")
        self.assertEqual(nm.derive_project("/Users/x/CRM-WA/", None), "CRM WA")

    def test_cwd_subdirectory_resolves_to_the_project_root_named_by_the_slug(self):
        cwd = os.path.join(self.proj, "scripts", "inner")
        self.assertEqual(nm.derive_project(cwd, self.slug), "Notes Skill")

    def test_cwd_unrelated_to_slug_uses_cwd_basename(self):
        self.assertEqual(
            nm.derive_project("/Users/x/other-thing", "-Users-x-different"),
            "Other Thing",
        )

    def test_from_slug_resolves_existing_directory(self):
        path = os.path.join(self.home, "Plugin Pro", "Fruit-ninja")
        os.makedirs(path)
        self.assertEqual(nm.derive_project(None, nm._slugify(path)), "Fruit Ninja")

    def test_from_slug_last_token_when_directory_is_gone(self):
        self.assertEqual(nm.derive_project(None, "-Users-nobody-gone-some-app"), "App")
        self.assertEqual(nm.derive_project("", "-Users-nobody-gone-some-app"), "App")

    def test_home_directory_never_leaks_the_username(self):
        self.assertEqual(nm.derive_project(self.home, None), "Home")
        self.assertEqual(nm.derive_project(None, nm._slugify(self.home)), "Home")

    def test_unknown_without_cwd_and_slug(self):
        self.assertEqual(nm.derive_project(None, None), "Unknown")

    def test_vault_target(self):
        ref = nm.MemoryRef("project", self.slug, "sub/a.md")
        self.assertEqual(
            nm.vault_target(ref, self.proj),
            ("Memory/Claude Code/Notes Skill/sub/a.md", "Notes Skill"),
        )
        self.assertEqual(
            nm.vault_target(nm.MemoryRef("global", None, "foo.md")),
            ("Memory/Claude Code/_Global/foo.md", "_Global"),
        )
        self.assertNotIn(self.home, nm.vault_target(ref, self.proj)[0])
        self.assertNotIn("/", nm.derive_project("/a/b/we:ird*name", None))


# --------------------------------------------------------------------------- frontmatter conversion


class ConvertTests(EnvTestCase):
    def convert(self, text, stem="stem", project="Notes Skill"):
        return nm.convert_memory(text, stem, project, "2026-12-04")

    def test_with_metadata_type(self):
        out = self.convert(MEMORY_TEXT, stem="sample-design-preferences")
        self.assertEqual(
            out,
            "---\n"
            "type: memory\n"
            "project: Notes Skill\n"
            "category: claude-code-memory\n"
            "memory_type: feedback\n"
            "source: claude-code\n"
            "redacted: true\n"
            "tags: [memory, memory/claude-code]\n"
            'summary: "UI preferences: compact, 14px minimum"\n'
            "updated: 2026-12-04\n"
            "---\n"
            "# sample-design-preferences\n"
            "\n"
            "Wants clean and compact UI.\n",
        )
        self.assertNotIn("originSessionId", out)
        self.assertNotIn("node_type", out)

    def test_without_frontmatter(self):
        out = self.convert("Just a note.\n\n- one\n- two\n", stem="loose-note")
        meta, body = nm.parse_frontmatter(out)
        self.assertEqual(meta["summary"], "")
        self.assertNotIn("memory_type", meta)
        self.assertEqual(body, "# loose-note\n\nJust a note.\n\n- one\n- two\n")

    def test_top_level_type_is_used_when_metadata_has_none(self):
        meta, _ = nm.parse_frontmatter(
            self.convert("---\nname: n\ntype: user\n---\nbody\n")
        )
        self.assertEqual(meta["memory_type"], "user")

    def test_description_with_colon_and_quotes_round_trips(self):
        description = 'Rule: use "bun" not npm, it\'s faster \\ really'
        for line in (
            "description: " + description,  # plain scalar with colon and quotes
            'description: "'
            + description.replace("\\", "\\\\").replace('"', '\\"')
            + '"',  # double-quoted
        ):
            out = self.convert("---\nname: n\n%s\n---\nbody\n" % line)
            meta, _ = nm.parse_frontmatter(out)
            self.assertEqual(meta["summary"], description, line)
            summary_line = [ln for ln in out.split("\n") if ln.startswith("summary:")][
                0
            ]
            self.assertTrue(
                summary_line.startswith('summary: "') and summary_line.endswith('"')
            )

    def test_single_quoted_description(self):
        meta, _ = nm.parse_frontmatter(
            self.convert("---\nname: n\ndescription: 'it''s: fine'\n---\nb\n")
        )
        self.assertEqual(meta["summary"], "it's: fine")

    def test_body_that_already_starts_with_h1_gets_no_second_h1(self):
        out = self.convert(
            "---\nname: n\ndescription: d\n---\n\n# Existing Title\n\ntext\n"
        )
        self.assertEqual(
            [ln for ln in out.split("\n") if ln.startswith("# ")], ["# Existing Title"]
        )
        self.assertTrue(out.endswith("---\n# Existing Title\n\ntext\n"))

    def test_h2_is_not_an_h1(self):
        out = self.convert("---\nname: n\n---\n## Section\n")
        self.assertIn("# n\n\n## Section\n", out)

    def test_crlf_and_bom(self):
        out = self.convert("﻿---\r\nname: crlf\r\ndescription: d\r\n---\r\nbody\r\n")
        self.assertIn("# crlf\n\nbody\n", out)
        self.assertNotIn("\r", out)

    def test_unclosed_frontmatter_is_treated_as_body(self):
        out = self.convert("---\nname: n\nno closing marker\n", stem="s")
        self.assertIn("# s\n\n---\nname: n\nno closing marker\n", out)

    def test_project_with_yaml_special_characters_is_quoted(self):
        self.assertIn(
            'project: "2026 Plan"\n', self.convert("body\n", project="2026 Plan")
        )
        self.assertIn('project: "true"\n', self.convert("body\n", project="true"))
        self.assertIn(
            "project: OneDrive 1 9 29\n",
            self.convert("body\n", project="OneDrive 1 9 29"),
        )

    def test_own_home_directory_and_other_absolute_paths_keep_only_the_last_component(
        self,
    ):
        body = "see %s/Downloads/x and %s2/y and /opt/thing and ~/a/b.py\n" % (
            self.home,
            self.home,
        )
        out = self.convert("---\nname: n\n---\n" + body)
        self.assertIn(
            "see [path]/x and [path]/y and [path]/thing and [path]/b.py\n", out
        )
        self.assertNotIn(self.home, out)

    def test_parse_frontmatter_nested_block(self):
        meta, body = nm.parse_frontmatter(MEMORY_TEXT)
        self.assertEqual(meta["name"], "sample-design-preferences")
        self.assertEqual(
            meta["metadata"],
            {"node_type": "memory", "type": "feedback", "originSessionId": "99ca4ef9"},
        )
        self.assertEqual(body, "\nWants clean and compact UI.\n")


# --------------------------------------------------------------------------- vault file name from the memory name


class VaultNameTests(EnvTestCase):
    def ref_for(self, path):
        ref = nm.classify_memory_path(path)
        self.assertIsNotNone(ref, path)
        return ref

    def test_name_based_path(self):
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        vault_path, content = nm.build_note(path, self.ref_for(path), self.proj)
        self.assertEqual(vault_path, LINKED_VAULT)
        self.assertIn("project: Notes Skill\n", content)

    def test_missing_name_falls_back_to_the_stem(self):
        for text in (
            "Just a note.\n",  # no frontmatter
            "---\ndescription: d\n---\nbody\n",  # no name key
            "---\nname:\ndescription: d\n---\nbody\n",  # name opens a block, no value
            '---\nname: ""\n---\nbody\n',
            "---\nname:    \n---\nbody\n",
        ):
            with self.subTest(text=text):
                path = self.write_memory("plain_note.md", text)
                vault_path, content = nm.build_note(path, self.ref_for(path), self.proj)
                self.assertEqual(
                    vault_path, "Memory/Claude Code/Notes Skill/plain_note.md"
                )
                self.assertNotIn("aliases:", content)

    def test_illegal_characters_are_sanitized(self):
        cases = {
            "a/b": "a b",
            "a\\b": "a b",
            'x:y*z?"<>|w': "x y z w",
            "a#b^c[d]e": "a b c d e",
            "tab\there\nnew\x01ctl": "tab here new ctl",
            "  spaced     out  ": "spaced out",
            "trailing dot.": "trailing dot",
            "kept-hyphen_and_underscore": "kept-hyphen_and_underscore",
            "Catatan Rencana \u00e9": "Catatan Rencana \u00e9",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(nm.memory_file_name({"name": raw}, "stem"), expected)
        for raw in ("///", "???", "..", "../..", "  ", "#^[]"):
            with self.subTest(raw=raw):
                self.assertEqual(nm.memory_file_name({"name": raw}, "stem"), "stem")
        self.assertEqual(nm.memory_file_name({"name": {"k": "v"}}, "stem"), "stem")
        self.assertEqual(nm.memory_file_name({}, "stem"), "stem")

    def test_sanitized_name_end_to_end(self):
        path = self.write_memory(
            "weird.md", "---\nname: Plan: 2026 #1 [draft]\n---\nbody\n"
        )
        vault_path, content = nm.build_note(path, self.ref_for(path), self.proj)
        self.assertEqual(
            vault_path, "Memory/Claude Code/Notes Skill/Plan 2026 1 draft.md"
        )
        self.assertIn('aliases: ["weird"]\n', content)
        # The H1 keeps the name as written; only the file name is sanitized.
        self.assertIn("# Plan: 2026 #1 [draft]\n", content)

    def test_nested_subfolder_is_preserved(self):
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT, sub="area/deeper")
        vault_path, _ = nm.build_note(path, self.ref_for(path), self.proj)
        self.assertEqual(
            vault_path,
            "Memory/Claude Code/Notes Skill/area/deeper/reference-api-key-signup-flow.md",
        )

    def test_global_scope_uses_the_name(self):
        gdir = os.path.join(self.cfg, "memory")
        os.makedirs(gdir)
        path = os.path.join(gdir, LINKED_STEM + ".md")
        with open(path, "w") as f:
            f.write(LINKED_TEXT)
        vault_path, _ = nm.build_note(path, self.ref_for(path))
        self.assertEqual(
            vault_path, "Memory/Claude Code/_Global/reference-api-key-signup-flow.md"
        )

    def test_vault_target_with_name(self):
        ref = nm.MemoryRef("project", self.slug, "sub/a_b.md")
        self.assertEqual(
            nm.vault_target(ref, self.proj, "a-b"),
            ("Memory/Claude Code/Notes Skill/sub/a-b.md", "Notes Skill"),
        )
        self.assertEqual(
            nm.vault_target(nm.MemoryRef("global", None, "a_b.md"), None, "a-b"),
            ("Memory/Claude Code/_Global/a-b.md", "_Global"),
        )

    def test_the_file_is_read_once(self):
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        with mock.patch.object(nm, "read_text", wraps=nm.read_text) as spy:
            nm.build_note(path, self.ref_for(path), self.proj)
        self.assertEqual(spy.call_count, 1)

    def test_aliases_only_when_the_stem_differs_from_the_name(self):
        same = nm.convert_memory(LINKED_TEXT, LINKED_NAME, "Notes Skill", "2026-12-04")
        self.assertNotIn("aliases:", same)
        differs = nm.convert_memory(
            LINKED_TEXT, LINKED_STEM, "Notes Skill", "2026-12-04"
        )
        self.assertEqual(
            [ln for ln in differs.split("\n") if ln.startswith("aliases:")],
            ['aliases: ["reference_api_key_signup_flow"]'],
        )
        no_name = nm.convert_memory("body\n", "loose_note", "Notes Skill", "2026-12-04")
        self.assertNotIn("aliases:", no_name)
        # Compared with the sanitized vault file name, not the raw frontmatter name.
        sanitized_same = nm.convert_memory(
            "---\nname: x/y\n---\nb\n", "x y", "Notes Skill", "2026-12-04"
        )
        self.assertNotIn("aliases:", sanitized_same)
        sanitized_differs = nm.convert_memory(
            "---\nname: x/y\n---\nb\n", "x-y", "Notes Skill", "2026-12-04"
        )
        self.assertIn('aliases: ["x-y"]\n', sanitized_differs)

    def test_aliases_follow_tags_and_keep_the_other_keys_in_order(self):
        out = nm.convert_memory(LINKED_TEXT, LINKED_STEM, "Notes Skill", "2026-12-04")
        self.assertTrue(
            out.startswith(
                "---\n"
                "type: memory\n"
                "project: Notes Skill\n"
                "category: claude-code-memory\n"
                "memory_type: reference\n"
                "source: claude-code\n"
                "redacted: true\n"
                "tags: [memory, memory/claude-code]\n"
                'aliases: ["reference_api_key_signup_flow"]\n'
                'summary: "How API keys are issued"\n'
                "updated: 2026-12-04\n"
                "---\n"
            ),
            out,
        )
        # The body, including the wikilink, is copied unchanged.
        self.assertTrue(
            out.endswith("Related: [[feedback-sample-design-preferences]].\n")
        )

    def test_alias_with_yaml_special_characters_is_quoted(self):
        out = nm.convert_memory(
            "---\nname: n\n---\nb\n", 'we"ird: stem \\ x', "Notes Skill", "2026-12-04"
        )
        self.assertIn('aliases: ["we\\"ird: stem \\\\ x"]\n', out)


# --------------------------------------------------------------------------- response parsing


class ParseResponseTests(unittest.TestCase):
    RESULT = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"content": [{"type": "text", "text": "ok"}]},
    }

    def test_json_body(self):
        msg = nm.parse_mcp_body("application/json", json.dumps(self.RESULT), 2)
        self.assertEqual(msg, self.RESULT)

    def test_json_batch_picks_matching_id(self):
        other = {"jsonrpc": "2.0", "id": 9, "result": {}}
        msg = nm.parse_mcp_body("application/json", json.dumps([other, self.RESULT]), 2)
        self.assertEqual(msg["id"], 2)

    def test_sse_body(self):
        body = "event: message\ndata: " + json.dumps(self.RESULT) + "\n\n"
        self.assertEqual(nm.parse_mcp_body("text/event-stream", body, 2), self.RESULT)

    def test_sse_skips_notifications_and_handles_crlf_and_split_data(self):
        notification = {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {},
        }
        pretty = json.dumps(self.RESULT, indent=1).split("\n")
        body = (
            "id: 1\r\ndata: "
            + json.dumps(notification)
            + "\r\n\r\n"
            + "event: message\r\n"
            + "".join("data: %s\r\n" % ln for ln in pretty)
            + "\r\n"
        )
        self.assertEqual(
            nm.parse_mcp_body("text/event-stream; charset=utf-8", body, 2), self.RESULT
        )

    def test_sse_without_content_type_is_sniffed(self):
        self.assertEqual(
            nm.parse_mcp_body("", "data:" + json.dumps(self.RESULT) + "\n\n", 2),
            self.RESULT,
        )

    def test_error_response_is_returned(self):
        err = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "nope"}}
        self.assertEqual(nm.parse_mcp_body("application/json", json.dumps(err), 2), err)

    def test_empty_and_garbage(self):
        self.assertIsNone(nm.parse_mcp_body("application/json", "", 2))
        self.assertIsNone(nm.parse_mcp_body("application/json", "not json", 2))
        self.assertIsNone(nm.parse_mcp_body("text/event-stream", "event: ping\n\n", 2))


# --------------------------------------------------------------------------- hook: no-op paths


class HookNoopTests(EnvTestCase):
    def test_non_memory_path_is_silent_and_makes_no_network_call(self):
        server = self.start_server()
        for path in (
            "/tmp/x.txt",
            os.path.join(self.proj, "README.md"),
            os.path.join(self.mem_dir, "MEMORY.md"),
        ):
            code, out = self.run_hook(self.hook_payload(path))
            self.assertEqual((code, out), (0, ""), path)
        self.assertEqual(server.state.requests, [])
        self.assertFalse(os.path.exists(self.state_dir))

    def test_other_tools_malformed_and_empty_input(self):
        path = self.write_memory()
        self.assertEqual(self.run_hook(self.hook_payload(path, tool="Read")), (0, ""))
        self.assertEqual(self.run_hook("not json"), (0, ""))
        self.assertEqual(self.run_hook(""), (0, ""))
        self.assertEqual(self.run_hook("[1, 2]"), (0, ""))
        self.assertEqual(
            self.run_hook({"tool_name": "Write", "tool_input": "oops"}), (0, "")
        )
        self.assertEqual(
            self.run_hook({"tool_name": "Write", "tool_input": {}}), (0, "")
        )

    def test_missing_file_is_logged_not_reported(self):
        gone = os.path.join(self.mem_dir, "gone.md")
        code, out = self.run_hook(self.hook_payload(gone))
        self.assertEqual((code, out), (0, ""))
        with open(os.path.join(self.state_dir, "sync.log")) as f:
            self.assertIn("cannot read memory file gone.md", f.read())


# --------------------------------------------------------------------------- hook: full path against the fake server


QUEUED = "Memory file queued for Haiku summary and sync to the notes vault at %s."
QUEUED_NO_PATH = "Memory file queued for Haiku summary and sync to the notes vault."


def expected_note(
    summary_line,
    body,
    memory_type="feedback",
    name="sample-design-preferences",
    written=True,
):
    """The vault note for MEMORY_TEXT when the fake claude answers with its default summary.

    written=True is the note as it lands in the vault: the memory file is created during the
    test, so a note that is new gets today as `valid_from`. written=False is the note as the
    summary pipeline renders it, before the validity fields are added at write time.
    """
    today = time.strftime("%Y-%m-%d")
    validity = "valid_from: %s\nvalidity: current\n" % today if written else ""
    return (
        "---\n"
        "type: memory\n"
        "project: Notes Skill\n"
        "category: claude-code-memory\n"
        "memory_type: %s\n"
        "source: claude-code\n"
        "redacted: true\n"
        "summarized_by: haiku\n"
        "tags: [memory, memory/claude-code]\n"
        'summary: "%s"\n'
        "updated: %s\n"
        "%s"
        "---\n"
        "# %s\n"
        "\n"
        "%s" % (memory_type, summary_line, today, validity, name, body)
    )


class HookSyncTests(EnvTestCase):
    """The hook only queues a worker; the worker (run in-process here) summarizes and writes."""

    def sync(self, path, **kw):
        out, popen, log = self.hook_then_worker(self.hook_payload(path, **kw))
        return out, log

    def test_hook_queues_and_the_worker_mirrors_over_json_and_sse(self):
        for sse in (False, True):
            with self.subTest(sse=sse):
                server = self.start_server()
                server.state.sse = sse
                self.write_token()
                out, log = self.sync(self.write_memory())
                self.assertEqual(self.context_of(out), QUEUED % EXPECTED_VAULT)
                self.assertEqual(len(server.state.writes), 1)
                write = server.state.writes[0]
                self.assertEqual(write["path"], EXPECTED_VAULT)
                self.assertEqual(
                    write["content"],
                    expected_note(
                        "Ringkasan Wants clean and compact UI.",
                        "## Ringkasan\n\nCatatan: Wants clean and compact UI.\n",
                    ),
                )
                self.assertNotIn(self.home, write["path"] + write["content"])
                self.assertIn("OK mirrored " + EXPECTED_VAULT, log)

    def test_the_raw_body_never_reaches_the_vault(self):
        server = self.start_server()
        self.write_token()
        self.write_memory(
            "raw.md",
            "---\nname: raw-one\n---\nFirst line.\nSecond line with detail.\n",
        )
        self.sync(os.path.join(self.mem_dir, "raw.md"))
        content = server.state.writes[0]["content"]
        self.assertIn("Catatan: First line.", content)
        self.assertNotIn("Second line with detail", content)

    def test_mcp_request_sequence_and_headers(self):
        server = self.start_server()
        self.write_token()
        self.sync(self.write_memory())
        reqs = server.state.requests
        self.assertEqual(
            [r["body"].get("method") for r in reqs],
            ["initialize", "notifications/initialized", "tools/call", "tools/call"],
        )
        self.assertTrue(
            all(r["headers"]["authorization"] == "Bearer at-valid" for r in reqs)
        )
        self.assertTrue(
            all("text/event-stream" in r["headers"]["accept"] for r in reqs)
        )
        self.assertNotIn("mcp-session-id", reqs[0]["headers"])
        self.assertNotIn("mcp-protocol-version", reqs[0]["headers"])
        for r in reqs[1:]:
            self.assertEqual(r["headers"]["mcp-session-id"], SESSION_ID)
            self.assertEqual(r["headers"]["mcp-protocol-version"], NEGOTIATED_PROTOCOL)
        self.assertEqual(reqs[2]["body"]["params"]["name"], "vault_read")
        self.assertEqual(reqs[3]["body"]["params"]["name"], "vault_write")
        info = reqs[0]["body"]["params"]["clientInfo"]
        self.assertEqual(set(info), {"name", "version"})

    def test_edit_tool_summarizes_the_file_as_it_is_on_disk(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory()
        with open(path, "a") as f:
            f.write("An appended line that the Edit diff does not carry.\n")
        payload = self.hook_payload(path, tool="Edit")
        payload["tool_input"].update({"old_string": "x", "new_string": "y"})
        out, popen, log = self.hook_then_worker(payload)
        self.assertEqual(len(server.state.writes), 1)
        self.assertIn("An appended line", self.claude_calls()[0]["stdin"])

    def test_nested_file_keeps_its_subfolder(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory(name="deep.md", sub="area")
        self.sync(path, tool="MultiEdit")
        self.assertEqual(
            server.state.writes[0]["path"],
            "Memory/Claude Code/Notes Skill/area/sample-design-preferences.md",
        )

    def test_project_name_from_cwd_subdirectory(self):
        server = self.start_server()
        self.write_token()
        cwd = os.path.join(self.proj, "scripts")
        os.makedirs(cwd)
        self.sync(self.write_memory(), cwd=cwd)
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)
        self.assertEqual(self.popen.call_args[0][0][-2:], ["--cwd", cwd])

    def test_missing_cwd_falls_back_to_slug(self):
        server = self.start_server()
        self.write_token()
        payload = self.hook_payload(self.write_memory())
        del payload["cwd"]
        out, popen, log = self.hook_then_worker(payload)
        self.assertNotIn("--cwd", popen.call_args[0][0])
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)

    def test_vault_path_follows_the_frontmatter_name(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        out, log = self.sync(path)
        self.assertEqual(self.context_of(out), QUEUED % LINKED_VAULT)
        self.assertEqual(len(server.state.writes), 1)
        write = server.state.writes[0]
        self.assertEqual(write["path"], LINKED_VAULT)
        self.assertIn('aliases: ["reference_api_key_signup_flow"]\n', write["content"])

    def test_wikilinks_survive_the_summary(self):
        server = self.start_server()
        self.write_token()
        self.sync(self.write_memory(LINKED_STEM + ".md", LINKED_TEXT))
        self.assertIn(
            "[[feedback-sample-design-preferences]]", server.state.writes[0]["content"]
        )

    def test_global_memory_goes_to_global_folder(self):
        server = self.start_server()
        self.write_token()
        gdir = os.path.join(self.cfg, "memory")
        os.makedirs(gdir)
        path = os.path.join(gdir, "shared.md")
        with open(path, "w") as f:
            f.write("---\nname: shared\ndescription: s\n---\nbody\n")
        out, log = self.sync(path)
        self.assertIn("Memory/Claude Code/_Global/shared.md", self.context_of(out))
        self.assertIn("project: _Global", server.state.writes[0]["content"])


class HookQueueTests(EnvTestCase):
    """What the hook itself does: queue, never summarize, never touch the vault."""

    def test_the_hook_spawns_one_detached_worker_and_does_nothing_else(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory()
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(code, 0)
        self.assertEqual(self.context_of(out), QUEUED % EXPECTED_VAULT)
        self.assertEqual(self.popen.call_count, 1)
        args, kwargs = self.popen.call_args
        self.assertEqual(
            args[0], [sys.executable, nm.SCRIPT_PATH, "worker", path, "--cwd", self.proj]
        )
        self.assertEqual(
            kwargs,
            {
                "start_new_session": True,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            },
        )
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.requests, [])

    def test_the_hook_reads_only_the_head_of_the_file(self):
        self.write_token()
        text = MEMORY_TEXT + "filler line\n" * 10000
        path = self.write_memory("big.md", text)
        with mock.patch.object(nm, "read_text", side_effect=AssertionError("full read")):
            code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(self.context_of(out), QUEUED % EXPECTED_VAULT)

    def test_summarizer_session_is_a_noop(self):
        self.start_server()
        self.write_token()
        path = self.write_memory()
        os.environ["NOTES_SYNC_CHILD"] = "1"
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.popen.call_count, 0)
        self.assertEqual(self.sync_log(), "")
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "locks")))

    def test_not_logged_in_does_not_spawn(self):
        path = self.write_memory()
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(code, 0)
        self.assertIn("not logged in", self.context_of(out))
        self.assertEqual(self.popen.call_count, 0)
        self.assertEqual(self.claude_calls(), [])

    def test_worker_that_cannot_start_is_reported(self):
        self.write_token()
        path = self.write_memory()
        code, out = self.run_hook(
            self.hook_payload(path), popen_side_effect=OSError("no fork")
        )
        self.assertEqual(code, 0)
        msg = self.context_of(out)
        self.assertIn("could not start the background worker", msg)
        self.assertIn(EXPECTED_VAULT, msg)
        self.assertIn("cannot start the sync worker", self.sync_log())

    def test_a_vault_path_that_cannot_be_derived_is_left_out_of_the_message(self):
        self.write_token()
        path = self.write_memory()
        with mock.patch.object(nm, "quick_vault_path", side_effect=ValueError("boom")):
            code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(self.context_of(out), QUEUED_NO_PATH)
        self.assertEqual(self.popen.call_count, 1)

    def test_a_missing_file_is_logged_and_not_queued(self):
        self.write_token()
        code, out = self.run_hook(self.hook_payload(os.path.join(self.mem_dir, "gone.md")))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.popen.call_count, 0)
        self.assertIn("cannot read memory file gone.md", self.sync_log())



# --------------------------------------------------------------------------- hook: authentication paths


class AuthPathTests(EnvTestCase):
    def test_401_triggers_one_refresh_and_a_retry(self):
        server = self.start_server()
        self.write_token(
            access="at-stale"
        )  # not expired by time, but the server rejects it
        log = self.run_worker(self.write_memory())
        self.assertIn("OK mirrored " + EXPECTED_VAULT, log)
        self.assertEqual(len(server.state.refresh_hits), 1)
        hit = server.state.refresh_hits[0]
        self.assertEqual(
            (hit["client_id"], hit["resource"], hit["refresh_token"]),
            ("cid-test", server.mcp, "rt-old"),
        )
        auths = [
            r["headers"]["authorization"]
            for r in server.state.requests
            if r["body"].get("method") == "initialize"
        ]
        self.assertEqual(auths, ["Bearer at-stale", "Bearer at-new-1"])
        self.assertEqual(len(server.state.writes), 1)
        tok = nm.load_token()
        self.assertEqual(
            (tok["access_token"], tok["refresh_token"]), ("at-new-1", "rt-new")
        )
        self.assertGreater(tok["expires_at"], time.time() + 3000)
        self.assertEqual(stat.S_IMODE(os.stat(nm.token_path()).st_mode), 0o600)

    def test_expired_token_is_refreshed_before_the_call(self):
        server = self.start_server()
        self.write_token(access="at-old", expires_in=-10)
        log = self.run_worker(self.write_memory())
        self.assertIn("OK mirrored", log)
        self.assertEqual(len(server.state.refresh_hits), 1)
        self.assertEqual(
            {r["headers"]["authorization"] for r in server.state.requests},
            {"Bearer at-new-1"},
        )

    def test_server_rejecting_the_refreshed_token_stops_after_one_retry(self):
        server = self.start_server()
        server.state.refresh_valid_token = False
        self.write_token(access="at-stale")
        log = self.run_worker(self.write_memory())
        self.assertIn("server rejected the refreshed access token", log)
        self.assertEqual(len(server.state.refresh_hits), 1)
        self.assertEqual(server.state.writes, [])

    def test_refresh_failure_reports_the_reason(self):
        server = self.start_server()
        server.state.expected_refresh = "something-else"
        self.write_token(access="at-stale")
        log = self.run_worker(self.write_memory())
        self.assertIn("ERROR sync failed: token refresh failed (invalid_grant)", log)
        self.assertIn(EXPECTED_VAULT, log)
        self.assertEqual(server.state.writes, [])

    def test_token_already_refreshed_by_another_process_is_reused(self):
        server = self.start_server()
        self.write_token(access="at-fresh")
        stale = {
            "access_token": "at-stale",
            "refresh_token": "rt-old",
            "token_endpoint": server.token,
        }
        got = nm.refresh_access_token(stale, nm.Budget(5))
        self.assertEqual(got["access_token"], "at-fresh")
        self.assertEqual(server.state.refresh_hits, [])

    def test_parallel_syncs_refresh_a_single_use_refresh_token_only_once(self):
        server = self.start_server()
        server.state.single_use_refresh = True
        self.write_token(access="at-old", expires_in=-10)
        errors = []

        def push(i):
            try:
                nm.vault_write_with_auth(
                    "Memory/Claude Code/Notes Skill/p%d.md" % i, "body %d" % i
                )
            except Exception as e:  # collected and asserted below
                errors.append(e)

        threads = [threading.Thread(target=push, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(server.state.refresh_hits), 1)
        self.assertEqual(len(server.state.writes), 5)

    def test_expired_token_without_refresh_token(self):
        self.start_server()
        self.write_token(access="at-old", refresh="", expires_in=-10)
        log = self.run_worker(self.write_memory())
        self.assertIn("no refresh token", log)

    def test_not_logged_in(self):
        server = self.start_server()
        path = self.write_memory()
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(code, 0)
        msg = self.context_of(out)
        self.assertIn("Memory sync to the notes vault failed", msg)
        self.assertIn("not logged in", msg)
        self.assertIn(EXPECTED_VAULT, msg)
        self.assertIn('python3 "%s" push' % os.path.abspath(SCRIPT), msg)
        self.assertIn("do not write the raw file content", msg)
        self.assertNotIn("vault_write", msg)
        self.assertIn('python3 "%s" login' % os.path.abspath(SCRIPT), msg)
        self.assertEqual(server.state.requests, [])
        self.assertEqual(self.popen.call_count, 0)
        self.assertEqual(self.claude_calls(), [])
        with open(os.path.join(self.state_dir, "sync.log")) as f:
            log = f.read()
        self.assertIn("ERROR", log)
        self.assertIn("not logged in", log)
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(self.state_dir, "sync.log")).st_mode),
            0o600,
        )


# --------------------------------------------------------------------------- validity fields


SUPERSEDED_NOTE = (
    "---\n"
    "type: memory\n"
    "project: Notes Skill\n"
    "updated: 2026-11-30\n"
    "valid_from: 2026-03-02\n"
    "validity: superseded\n"
    'superseded_by: "[[Newer note]]"\n'
    "valid_until: 2026-05-01\n"
    "---\n"
    "# sample-design-preferences\n"
    "\n"
    "Old body.\n"
)


class TemporalFieldsTests(unittest.TestCase):
    TODAY = "2026-12-09"

    def lines(self, existing, source_date="2026-10-02"):
        return nm.temporal_fields(existing, source_date, self.TODAY)

    def test_a_new_note_starts_current_on_the_date_the_memory_file_was_created(self):
        self.assertEqual(
            self.lines(None), ["valid_from: 2026-10-02", "validity: current"]
        )

    def test_without_a_usable_source_date_a_new_note_starts_today(self):
        for source in (None, "", "not a date", "2026-13-45"):
            with self.subTest(source=source):
                self.assertEqual(
                    self.lines(None, source),
                    ["valid_from: 2026-12-09", "validity: current"],
                )

    def test_an_existing_note_keeps_its_fields(self):
        self.assertEqual(
            self.lines(SUPERSEDED_NOTE),
            [
                "valid_from: 2026-03-02",
                "validity: superseded",
                'superseded_by: "[[Newer note]]"',
                "valid_until: 2026-05-01",
            ],
        )

    def test_historical_is_carried_and_needs_no_other_field(self):
        note = "---\nvalid_from: 2026-04-01\nvalidity: historical\n---\nbody\n"
        self.assertEqual(
            self.lines(note), ["valid_from: 2026-04-01", "validity: historical"]
        )

    def test_superseded_by_and_valid_until_are_dropped_unless_the_note_is_superseded(self):
        note = (
            "---\nvalid_from: 2026-04-01\nvalidity: current\n"
            'superseded_by: "[[X]]"\nvalid_until: 2026-05-01\n---\nbody\n'
        )
        self.assertEqual(
            self.lines(note), ["valid_from: 2026-04-01", "validity: current"]
        )

    def test_unusable_values_fall_back_to_the_defaults(self):
        note = "---\nvalid_from: sometime\nvalidity: maybe\n---\nbody\n"
        self.assertEqual(
            self.lines(note), ["valid_from: 2026-10-02", "validity: current"]
        )

    def test_a_valid_from_in_the_future_is_clamped_to_today(self):
        note = "---\nvalid_from: 2027-01-01\nvalidity: current\n---\nbody\n"
        self.assertEqual(
            self.lines(note), ["valid_from: 2026-12-09", "validity: current"]
        )

    def test_an_existing_note_without_the_fields_gets_the_defaults(self):
        note = "---\ntype: memory\nupdated: 2026-11-30\n---\nbody\n"
        self.assertEqual(
            self.lines(note), ["valid_from: 2026-10-02", "validity: current"]
        )

    def test_the_fields_go_right_after_updated(self):
        rendered = "---\ntype: memory\nupdated: 2026-12-09\n---\n# Title\n\nBody\n"
        out = nm.apply_temporal(rendered, None, "2026-10-02", self.TODAY)
        self.assertEqual(
            out,
            "---\ntype: memory\nupdated: 2026-12-09\n"
            "valid_from: 2026-10-02\nvalidity: current\n---\n# Title\n\nBody\n",
        )

    def test_a_body_line_that_looks_like_updated_is_left_alone(self):
        rendered = "---\ntype: memory\n---\n# Title\n\nupdated: yes\n"
        out = nm.apply_temporal(rendered, None, "2026-10-02", self.TODAY)
        self.assertEqual(
            out,
            "---\ntype: memory\nvalid_from: 2026-10-02\nvalidity: current\n"
            "---\n# Title\n\nupdated: yes\n",
        )

    def test_source_date_uses_the_creation_time_when_the_system_has_one(self):
        born = time.mktime((2026, 9, 17, 12, 0, 0, 0, 0, -1))
        stat_result = mock.Mock(st_birthtime=born, st_mtime=time.time())
        with mock.patch.object(nm.os, "stat", return_value=stat_result):
            self.assertEqual(nm.memory_source_date("/x/y.md"), "2026-09-17")

    def test_source_date_falls_back_to_the_modification_time(self):
        modified = time.mktime((2026, 10, 5, 12, 0, 0, 0, 0, -1))
        stat_result = mock.Mock(spec=["st_mtime"], st_mtime=modified)
        with mock.patch.object(nm.os, "stat", return_value=stat_result):
            self.assertEqual(nm.memory_source_date("/x/y.md"), "2026-10-05")

    def test_source_date_of_a_missing_file_is_none(self):
        self.assertIsNone(nm.memory_source_date("/nonexistent/dir/y.md"))


class TemporalSyncTests(EnvTestCase):
    def sync(self, path):
        out, popen, log = self.hook_then_worker(self.hook_payload(path))
        return out, log

    def test_a_note_that_exists_keeps_its_validity_fields_when_it_is_rewritten(self):
        server = self.start_server()
        server.state.files[EXPECTED_VAULT] = SUPERSEDED_NOTE
        self.write_token()
        self.sync(self.write_memory())
        self.assertEqual(server.state.reads, [EXPECTED_VAULT])
        content = server.state.writes[0]["content"]
        head = content.split("\n---\n", 1)[0]
        for line in (
            "valid_from: 2026-03-02",
            "validity: superseded",
            'superseded_by: "[[Newer note]]"',
            "valid_until: 2026-05-01",
        ):
            self.assertEqual(head.split("\n").count(line), 1, line)
        self.assertIn("\nupdated: %s\n" % time.strftime("%Y-%m-%d"), content)
        self.assertNotIn("Old body", content)  # the body is the new summary

    def test_a_new_note_gets_the_creation_date_of_the_memory_file(self):
        server = self.start_server()
        self.write_token()
        with mock.patch.object(nm, "memory_source_date", return_value="2026-09-17"):
            self.sync(self.write_memory())
        content = server.state.writes[0]["content"]
        self.assertIn("\nupdated: %s\nvalid_from: 2026-09-17\nvalidity: current\n---\n" % time.strftime("%Y-%m-%d"), content)

    def test_the_write_carries_the_version_that_was_read(self):
        server = self.start_server()
        server.state.files[EXPECTED_VAULT] = SUPERSEDED_NOTE
        server.state.versions[EXPECTED_VAULT] = "v-123"
        self.write_token()
        self.sync(self.write_memory())
        self.assertEqual(server.state.writes[0]["ifMatch"], "v-123")

    def test_a_note_without_a_version_is_written_without_if_match(self):
        server = self.start_server()
        self.write_token()
        self.sync(self.write_memory())
        self.assertNotIn("ifMatch", server.state.writes[0])

    def test_a_failed_read_stops_the_sync_and_writes_nothing(self):
        server = self.start_server()
        server.state.read_error = "Obsidian is busy"
        self.write_token()
        out, log = self.sync(self.write_memory())
        self.assertEqual(server.state.writes, [])
        self.assertIn("ERROR sync failed: ", log)
        self.assertIn("vault_read failed: Obsidian is busy", log)

    def test_inline_date_fields_in_the_summary_survive_the_redaction(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "Status layanan.",
                "body": "## Keputusan & alasan\n\n- Server lama dipakai. [superseded:: 2026-12-05]\n- Server baru dipakai. [since:: 2026-12-05]\n",
            }
        )
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 0, err)
        content = server.state.writes[0]["content"]
        self.assertIn("- Server lama dipakai. [superseded:: 2026-12-05]\n", content)
        self.assertIn("- Server baru dipakai. [since:: 2026-12-05]\n", content)

    def test_the_summary_prompt_asks_to_keep_the_inline_date_fields(self):
        self.assertIn("[since:: 2026-11-14]", nm.SUMMARY_PROMPT)
        self.assertIn("[superseded:: 2026-12-05]", nm.SUMMARY_PROMPT)
        self.assertIn("Never add one", nm.SUMMARY_PROMPT)

    def test_a_string_is_still_written_as_it_is(self):
        server = self.start_server()
        self.write_token()
        nm.vault_write_with_auth("Memory/x.md", "plain text\n")
        self.assertEqual(server.state.reads, [])
        self.assertEqual(
            server.state.writes, [{"path": "Memory/x.md", "content": "plain text\n"}]
        )


class FailurePathTests(EnvTestCase):
    def assertFailure(self, log, reason):
        self.assertIn("ERROR sync failed: ", log)
        self.assertIn(reason, log)
        self.assertIn(EXPECTED_VAULT, log)
        return log

    def test_tool_error_is_a_failure(self):
        server = self.start_server()
        server.state.tool_error = True
        self.write_token()
        log = self.run_worker(self.write_memory())
        self.assertFailure(log, "vault_write failed: boom: write rejected")

    def test_failure_message_reports_the_name_based_path(self):
        server = self.start_server()
        server.state.http_status = 500
        self.write_token()
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        log = self.run_worker(path)
        self.assertIn(LINKED_VAULT, log)
        self.assertNotIn(LINKED_STEM, log)

    def test_jsonrpc_error_is_a_failure(self):
        server = self.start_server()
        server.state.rpc_error = True
        self.write_token()
        log = self.run_worker(self.write_memory())
        self.assertFailure(log, "MCP error -32602: Unknown tool")

    def test_http_500_is_a_failure(self):
        server = self.start_server()
        server.state.http_status = 500
        self.write_token()
        log = self.run_worker(self.write_memory())
        self.assertFailure(log, "server returned HTTP 500")

    def test_unreachable_server_is_a_network_failure(self):
        os.environ["NOTES_MCP_URL"] = "http://127.0.0.1:1/mcp"
        self.write_token()
        log = self.run_worker(self.write_memory())
        self.assertFailure(log, "network error")

    def test_slow_server_hits_the_timeout(self):
        import socket

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)  # accepts connections at the kernel level, never answers
        self.addCleanup(listener.close)
        os.environ["NOTES_MCP_URL"] = (
            "http://127.0.0.1:%d/mcp" % listener.getsockname()[1]
        )
        self.write_token()
        started = time.monotonic()
        with mock.patch.object(nm, "NETWORK_TIMEOUT", 0.6):
            log = self.run_worker(self.write_memory())
        self.assertLess(time.monotonic() - started, 3)
        self.assertFailure(log, "network timeout")

    def test_secrets_never_reach_log_or_message(self):
        server = self.start_server()
        server.state.http_status = 500
        self.write_token(access="at-SECRET-VALUE", refresh="rt-SECRET-VALUE")
        everything = self.run_worker(self.write_memory())
        self.assertNotIn("SECRET-VALUE", everything)

    def test_scrub(self):
        text = nm.scrub(
            'Authorization: Bearer abc.def-123 refresh_token=zzz code":"q9" {"access_token": "tokvalue9"}'
        )
        for secret in ("abc.def-123", "zzz", "q9", "tokvalue9"):
            self.assertNotIn(secret, text)


# --------------------------------------------------------------------------- real entry point (subprocess)


class SubprocessTests(EnvTestCase):
    def run_script(self, args, stdin=""):
        env = dict(os.environ)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, SCRIPT] + args,
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def test_non_memory_hook_is_silent_and_fast(self):
        payload = json.dumps(
            {"tool_name": "Write", "tool_input": {"file_path": "/tmp/x.txt"}}
        )
        started = time.monotonic()
        proc = self.run_script(["hook"], payload)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertLess(time.monotonic() - started, 2)

    def test_hook_returns_before_haiku_answers_and_the_detached_worker_finishes(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_SLEEP"] = "2"  # Haiku is slow; the hook must not wait for it
        started = time.monotonic()
        proc = self.run_script(
            ["hook"], json.dumps(self.hook_payload(self.write_memory()))
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.context_of(proc.stdout), QUEUED % EXPECTED_VAULT)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(server.state.writes, [])  # the worker is still waiting for Haiku
        self.assertTrue(self.wait_for(lambda: "OK mirrored" in self.sync_log()))
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)
        calls = self.claude_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["child"], "1")
        self.assertEqual(calls[0]["cwd"], self.state_dir)

    def test_hook_end_to_end_name_based_path(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        proc = self.run_script(["hook"], json.dumps(self.hook_payload(path)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.context_of(proc.stdout), QUEUED % LINKED_VAULT)
        self.assertTrue(self.wait_for(lambda: "OK mirrored" in self.sync_log()))
        self.assertEqual(server.state.writes[0]["path"], LINKED_VAULT)

    def test_hook_inside_the_summarizer_session_does_nothing(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_CHILD"] = "1"
        proc = self.run_script(
            ["hook"], json.dumps(self.hook_payload(self.write_memory()))
        )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        time.sleep(1)  # a spawned worker would have started by now
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.requests, [])
        self.assertEqual(self.sync_log(), "")

    def test_hook_exits_zero_when_not_logged_in(self):
        proc = self.run_script(
            ["hook"], json.dumps(self.hook_payload(self.write_memory()))
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("not logged in", self.context_of(proc.stdout))

    def test_status_not_logged_in_exits_nonzero(self):
        proc = self.run_script(["status"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not logged in", proc.stdout)

    def test_hook_without_an_endpoint_exits_zero_fast_and_says_why(self):
        self.write_token()
        del os.environ["NOTES_MCP_URL"]
        started = time.monotonic()
        proc = self.run_script(
            ["hook"], json.dumps(self.hook_payload(self.write_memory()))
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        msg = self.context_of(proc.stdout)
        self.assertIn("endpoint is not configured", msg)
        self.assertIn(os.path.join(self.state_dir, "mcp-url.txt"), msg)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.claude_calls(), [])

    def test_status_and_login_without_an_endpoint_exit_nonzero_with_the_hint(self):
        del os.environ["NOTES_MCP_URL"]
        hint_file = os.path.join(self.state_dir, "mcp-url.txt")
        status = self.run_script(["status"])
        self.assertNotEqual(status.returncode, 0)
        self.assertIn("NOTES_MCP_URL", status.stdout)
        self.assertIn(hint_file, status.stdout)
        login = self.run_script(["login"])
        self.assertNotEqual(login.returncode, 0)
        self.assertEqual(login.stdout, "")
        self.assertIn("NOTES_MCP_URL", login.stderr)
        self.assertIn(hint_file, login.stderr)

    def test_scan_without_an_endpoint_exits_zero(self):
        del os.environ["NOTES_MCP_URL"]
        empty = os.path.join(self.tmp, "empty-config")
        os.makedirs(empty)
        proc = self.run_script(["scan", "--config-dir", empty])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("0 files", proc.stdout)

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))


# --------------------------------------------------------------------------- storage, status, logout, log


class StorageTests(EnvTestCase):
    def test_token_file_and_dir_modes_and_atomic_write(self):
        nm.save_token({"access_token": "a", "client_id": "c"})
        self.assertEqual(stat.S_IMODE(os.stat(self.state_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(nm.token_path()).st_mode), 0o600)
        nm.save_token({"access_token": "b", "client_id": "c"})
        self.assertEqual(nm.load_token()["access_token"], "b")
        self.assertEqual(os.listdir(self.state_dir), ["token.json"])

    def test_existing_state_dir_mode_is_left_alone(self):
        os.makedirs(self.state_dir, mode=0o755)
        os.chmod(self.state_dir, 0o755)
        nm.save_token({"access_token": "a"})
        self.assertEqual(stat.S_IMODE(os.stat(self.state_dir).st_mode), 0o755)

    def test_load_token_rejects_garbage(self):
        os.makedirs(self.state_dir)
        with open(nm.token_path(), "w") as f:
            f.write("{not json")
        self.assertIsNone(nm.load_token())

    def test_log_rotates_above_one_megabyte_and_scrubs(self):
        os.makedirs(self.state_dir)
        log = os.path.join(self.state_dir, "sync.log")
        with open(log, "w") as f:
            f.write("x" * (nm.LOG_MAX_BYTES + 10))
        nm.log(
            "ERROR", "failed with Authorization: Bearer abc.def and refresh_token=zzz"
        )
        self.assertTrue(os.path.exists(log + ".1"))
        with open(log) as f:
            content = f.read()
        self.assertLess(len(content), 1000)
        self.assertNotIn("abc.def", content)
        self.assertNotIn("zzz", content)
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)

    def test_status_logged_in_prints_no_secrets(self):
        self.write_token(access="at-SECRET", refresh="rt-SECRET")
        code, out, _ = self.run_cli(["status"])
        self.assertEqual(code, 0)
        self.assertIn("logged in", out)
        self.assertIn("refresh token: present", out)
        self.assertIn("expires", out)
        self.assertNotIn("SECRET", out)

    def test_status_not_logged_in(self):
        code, out, _ = self.run_cli(["status"])
        self.assertNotEqual(code, 0)
        self.assertIn("not logged in", out)

    def test_status_expired_without_refresh_token(self):
        self.write_token(refresh="", expires_in=-100)
        code, out, _ = self.run_cli(["status"])
        self.assertNotEqual(code, 0)
        self.assertIn("not logged in", out)

    def test_logout(self):
        self.write_token()
        code, out, _ = self.run_cli(["logout"])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(nm.token_path()))
        self.assertEqual(self.run_cli(["logout"])[0], 0)


# --------------------------------------------------------------------------- push and sync-all


class PushSyncAllTests(EnvTestCase):
    def populate(self):
        self.write_memory("a.md")
        self.write_memory(
            "b.md",
            "---\nname: b\ndescription: bee\nmetadata:\n  type: user\n---\nbody b\n",
        )
        self.write_memory("MEMORY.md", "- [a](a.md)\n")
        self.write_memory("deep.md", sub="area")
        os.makedirs(os.path.join(self.cfg, "memory"))
        with open(os.path.join(self.cfg, "memory", "shared.md"), "w") as f:
            f.write("---\nname: shared\n---\nglobal\n")
        with open(os.path.join(self.cfg, "memory", "MEMORY.md"), "w") as f:
            f.write("index\n")
        with open(os.path.join(self.mem_dir, "notes.txt"), "w") as f:
            f.write("ignored")

    # a.md and area/deep.md both hold MEMORY_TEXT, so both are named after its `name`.
    EXPECTED = [
        "Memory/Claude Code/Notes Skill/sample-design-preferences.md",
        "Memory/Claude Code/Notes Skill/area/sample-design-preferences.md",
        "Memory/Claude Code/Notes Skill/b.md",
        "Memory/Claude Code/_Global/shared.md",
    ]

    def test_dry_run_lists_vault_paths_without_any_network_call(self):
        self.populate()
        with mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        planned = [
            ln[len("plan: ") :] for ln in out.splitlines() if ln.startswith("plan: ")
        ]
        self.assertEqual(sorted(planned), sorted(self.EXPECTED))
        self.assertIn("4 planned", out)
        self.assertNotIn("MEMORY", out)
        self.assertFalse(os.path.exists(self.state_dir))

    def test_dry_run_without_env_scans_dot_cla_dirs_and_skips_duplicates(self):
        self.populate()
        del os.environ["CLAUDE_CONFIG_DIR"]
        other = os.path.join(self.home, ".claude")
        os.makedirs(os.path.join(other, "memory"))
        with open(os.path.join(other, "memory", "shared.md"), "w") as f:
            f.write("same vault path, different file\n")
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("skip (same vault path", out)
        self.assertEqual(
            out.count("Memory/Claude Code/_Global/shared.md"), 2
        )  # one plan line, one skip line

    def test_sync_all_pushes_every_file(self):
        server = self.start_server()
        self.write_token()
        self.populate()
        code, out, _ = self.run_cli(["sync-all"])
        self.assertEqual(code, 0, out)
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes), sorted(self.EXPECTED)
        )
        self.assertIn("4 mirrored, 0 failed", out)

    def test_sync_all_stops_on_auth_failure(self):
        server = self.start_server()
        self.populate()
        code, out, _ = self.run_cli(["sync-all"])
        self.assertEqual(code, 1)
        self.assertIn("not logged in", out)
        self.assertIn("stopping", out)
        self.assertEqual(out.count("FAIL"), 1)
        self.assertEqual(server.state.requests, [])

    def test_push_one_file(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory()
        code, out, _ = self.run_cli(["push", path])
        self.assertEqual(code, 0)
        self.assertIn("pushed: " + EXPECTED_VAULT, out)
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)

    def test_push_uses_the_name_based_path(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        code, out, _ = self.run_cli(["push", path])
        self.assertEqual(code, 0)
        self.assertIn("pushed: " + LINKED_VAULT, out)
        self.assertEqual(server.state.writes[0]["path"], LINKED_VAULT)

    def populate_with_name_collision(self):
        # Sorted walk order: api_key_signup_copy, feedback_other, plain_note, reference_api_key_...
        self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        self.write_memory(
            "api_key_signup_copy.md", LINKED_TEXT
        )  # same name, other stem
        self.write_memory("feedback_other.md", "---\nname: feedback-other\n---\nb\n")
        self.write_memory("plain_note.md", "No frontmatter.\n")

    NAME_COLLISION_PLANNED = [
        "Memory/Claude Code/Notes Skill/feedback-other.md",
        "Memory/Claude Code/Notes Skill/plain_note.md",
        "Memory/Claude Code/Notes Skill/reference-api-key-signup-flow.md",
    ]

    def test_dry_run_uses_name_based_paths_and_detects_duplicates(self):
        self.populate_with_name_collision()
        with mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        planned = [
            ln[len("plan: ") :] for ln in out.splitlines() if ln.startswith("plan: ")
        ]
        self.assertEqual(sorted(planned), self.NAME_COLLISION_PLANNED)
        skips = [ln for ln in out.splitlines() if ln.startswith("skip")]
        self.assertEqual(
            skips,
            [
                "skip (same vault path as api_key_signup_copy.md): "
                + LINKED_VAULT
                + " (from "
                + LINKED_STEM
                + ".md)"
            ],
        )
        self.assertIn("3 planned, 0 failed, 1 skipped", out)
        self.assertNotIn(LINKED_STEM + ".md\n", "\n".join(planned))
        self.assertFalse(os.path.exists(self.state_dir))

    def test_same_file_name_with_different_memory_names_is_not_a_duplicate(self):
        del os.environ["CLAUDE_CONFIG_DIR"]
        other = os.path.join(self.home, ".claude", "memory")
        os.makedirs(other)
        os.makedirs(os.path.join(self.cfg, "memory"))
        for d, name in ((os.path.join(self.cfg, "memory"), "one"), (other, "two")):
            with open(os.path.join(d, "shared.md"), "w") as f:
                f.write("---\nname: %s\n---\nbody\n" % name)
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("plan: Memory/Claude Code/_Global/one.md", out)
        self.assertIn("plan: Memory/Claude Code/_Global/two.md", out)
        self.assertIn("2 planned, 0 failed, 0 skipped", out)

    def test_different_file_names_with_the_same_memory_name_are_a_duplicate(self):
        del os.environ["CLAUDE_CONFIG_DIR"]
        other = os.path.join(self.home, ".claude", "memory")
        os.makedirs(other)
        os.makedirs(os.path.join(self.cfg, "memory"))
        for d, stem in (
            (os.path.join(self.cfg, "memory"), "shared_a"),
            (other, "shared_b"),
        ):
            with open(os.path.join(d, stem + ".md"), "w") as f:
                f.write("---\nname: shared-note\n---\nbody\n")
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Memory/Claude Code/_Global/shared-note.md"), 2)
        self.assertIn("1 planned, 0 failed, 1 skipped", out)

    def test_dry_run_reports_an_unreadable_file(self):
        os.symlink(
            os.path.join(self.tmp, "does-not-exist"),
            os.path.join(self.mem_dir, "broken.md"),
        )
        self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL broken.md:", out)
        self.assertIn("plan: " + LINKED_VAULT, out)
        self.assertIn("1 planned, 1 failed, 0 skipped", out)

    def test_sync_all_writes_name_based_paths_once_per_name(self):
        server = self.start_server()
        self.write_token()
        self.populate_with_name_collision()
        code, out, _ = self.run_cli(["sync-all"])
        self.assertEqual(code, 0, out)
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes), self.NAME_COLLISION_PLANNED
        )
        self.assertIn("3 mirrored, 0 failed, 1 skipped", out)

    def test_push_rejects_non_memory_file(self):
        code, out, err = self.run_cli(["push", os.path.join(self.proj, "README.md")])
        self.assertEqual(code, 2)
        self.assertIn("not a Claude Code memory file", err)

    def test_push_reports_failure(self):
        self.start_server()
        path = self.write_memory()
        code, out, err = self.run_cli(["push", path])
        self.assertEqual(code, 1)
        self.assertIn("not logged in", err)


# --------------------------------------------------------------------------- login (fake identity provider)


class LoginTests(EnvTestCase):
    def fake_browser(self):
        def open_url(url):
            threading.Thread(
                target=lambda: urllib.request.urlopen(url, timeout=10).read(),
                daemon=True,
            ).start()
            return True

        return mock.patch("webbrowser.open", side_effect=open_url)

    def test_discovery_uses_well_known_documents(self):
        server = self.start_server()
        meta = nm.discover_oauth(server.mcp)
        self.assertEqual(meta["token_endpoint"], server.base + "/token")
        self.assertEqual(meta["authorization_endpoint"], server.base + "/idp/auth")
        self.assertEqual(meta["registration_endpoint"], server.base + "/idp/register")

    def test_discovery_falls_back_to_default_paths(self):
        meta = nm.discover_oauth("http://127.0.0.1:1/mcp")
        self.assertEqual(meta["token_endpoint"], "http://127.0.0.1:1/.idp/token")

    def test_discovery_refuses_cleartext_remote_endpoints(self):
        with mock.patch.object(nm, "http_request", side_effect=nm.NetworkError("down")):
            with self.assertRaises(nm.SyncError):
                nm.discover_oauth("http://example.com/mcp")

    def test_login_flow(self):
        server = self.start_server()
        with self.fake_browser() as opener:
            code, out, err = self.run_cli(["login"])
        self.assertEqual(code, 0, out + err)
        opener.assert_called_once()
        st = server.state
        reg = st.register_hits[0]
        self.assertEqual(reg["token_endpoint_auth_method"], "none")
        self.assertEqual(
            sorted(reg["grant_types"]), ["authorization_code", "refresh_token"]
        )
        self.assertTrue(reg["redirect_uris"][0].startswith("http://127.0.0.1:"))
        self.assertTrue(reg["redirect_uris"][0].endswith("/callback"))
        q = st.auth_query
        self.assertEqual(
            (q["response_type"], q["client_id"], q["code_challenge_method"]),
            ("code", "cid-test", "S256"),
        )
        self.assertEqual(q["resource"], server.mcp)
        self.assertEqual(q["redirect_uri"], reg["redirect_uris"][0])
        self.assertNotIn("scope", q)
        ex = st.exchange_hits[0]
        self.assertEqual(
            (ex["client_id"], ex["resource"], ex["redirect_uri"]),
            ("cid-test", server.mcp, q["redirect_uri"]),
        )
        tok = nm.load_token()
        self.assertEqual(
            sorted(tok),
            [
                "access_token",
                "client_id",
                "expires_at",
                "refresh_token",
                "token_endpoint",
            ],
        )
        self.assertEqual(
            (tok["access_token"], tok["refresh_token"]), ("at-login", "rt-login")
        )
        self.assertEqual(tok["token_endpoint"], server.base + "/token")
        self.assertEqual(tok["client_id"], "cid-test")
        self.assertEqual(stat.S_IMODE(os.stat(nm.token_path()).st_mode), 0o600)
        self.assertIn(q["state"], out)  # the URL is printed
        self.assertNotIn("at-login", out + err)
        self.assertNotIn("rt-login", out + err)
        # the stored token works for a sync
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 0, err)
        self.assertIn("pushed: " + EXPECTED_VAULT, out)
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)

    def test_state_mismatch_is_ignored_and_login_times_out(self):
        server = self.start_server()
        server.state.bad_state = True
        with self.fake_browser():
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = nm.cmd_login(timeout=1.5)
        self.assertEqual(code, 1)
        self.assertIn("timed out", err.getvalue())
        self.assertEqual(server.state.exchange_hits, [])
        self.assertIsNone(nm.load_token())

    def test_scope_env_is_sent_when_set(self):
        server = self.start_server()
        os.environ["NOTES_MCP_SCOPE"] = "offline_access"
        with self.fake_browser():
            code, out, err = self.run_cli(["login"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(server.state.auth_query["scope"], "offline_access")


# --------------------------------------------------------------------------- endpoint configuration


class EndpointConfigTests(EnvTestCase):
    """The endpoint is NOTES_MCP_URL or <state dir>/mcp-url.txt. There is no built-in default."""

    def setUp(self):
        EnvTestCase.setUp(self)
        del os.environ["NOTES_MCP_URL"]  # drop the harness default: nothing is configured

    @property
    def url_file(self):
        return os.path.join(self.state_dir, "mcp-url.txt")

    def write_url_file(self, text):
        os.makedirs(self.state_dir, exist_ok=True)
        with open(self.url_file, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def assertHint(self, text):
        self.assertIn("endpoint is not configured", text)
        self.assertIn("NOTES_MCP_URL", text)
        self.assertIn(self.url_file, text)

    def unconfigured_server(self):
        """A running fake server that nothing points to; its request log proves nothing was sent."""
        server = self.start_server()
        del os.environ["NOTES_MCP_URL"]
        return server

    # resolution order

    def test_the_env_variable_wins_over_the_file(self):
        self.write_url_file("https://file.example/mcp\n")
        os.environ["NOTES_MCP_URL"] = "https://env.example/mcp"
        self.assertEqual(nm.mcp_url(), "https://env.example/mcp")

    def test_the_file_is_used_when_the_env_variable_is_unset_or_empty(self):
        self.write_url_file("https://file.example/mcp\n")
        self.assertEqual(nm.mcp_url(), "https://file.example/mcp")
        os.environ["NOTES_MCP_URL"] = ""
        self.assertEqual(nm.mcp_url(), "https://file.example/mcp")
        os.environ["NOTES_MCP_URL"] = "  "
        self.assertEqual(nm.mcp_url(), "https://file.example/mcp")

    def test_comment_and_blank_lines_in_the_file_are_skipped(self):
        self.write_url_file(
            "# the notes server\n"
            "\n"
            "   \n"
            "  # an indented comment\n"
            "  https://file.example/mcp  \n"
            "https://second.example/mcp\n"
        )
        self.assertEqual(nm.mcp_url(), "https://file.example/mcp")

    def test_the_file_may_use_crlf_and_a_byte_order_mark(self):
        self.write_url_file("\ufeff# notes\r\nhttps://file.example/mcp\r\n")
        self.assertEqual(nm.mcp_url(), "https://file.example/mcp")

    def test_neither_set_gives_none_and_creates_no_state(self):
        self.assertIsNone(nm.mcp_url())
        self.assertFalse(os.path.exists(self.state_dir))
        self.write_url_file("# only a comment\n\n")
        self.assertIsNone(nm.mcp_url())

    def test_an_unreadable_file_counts_as_not_configured(self):
        os.makedirs(self.url_file)  # exists, cannot be read as a file
        self.assertIsNone(nm.mcp_url())
        self.write_token()
        code, out = self.run_hook(self.hook_payload(self.write_memory()))
        self.assertEqual(code, 0)
        self.assertHint(self.context_of(out))
        self.assertEqual(self.popen.call_count, 0)

    def test_push_uses_the_endpoint_from_the_file(self):
        server = self.unconfigured_server()
        self.write_url_file("# notes\n" + server.mcp + "\n")
        self.write_token()
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 0, err)
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)

    # commands that need the endpoint

    def test_login_without_an_endpoint_exits_nonzero_and_sends_nothing(self):
        server = self.unconfigured_server()
        with mock.patch("webbrowser.open") as opener, mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            code, out, err = self.run_cli(["login"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertHint(err)
        opener.assert_not_called()
        st = server.state
        self.assertEqual(
            (st.requests, st.register_hits, st.exchange_hits, st.auth_query),
            ([], [], [], None),
        )
        self.assertIsNone(nm.load_token())

    def test_status_without_an_endpoint_says_so_and_exits_nonzero(self):
        self.write_token()
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, 1)
        self.assertHint(out)
        self.assertNotIn("endpoint: ", out)

    def test_status_shows_the_endpoint_from_the_file(self):
        self.write_url_file("https://file.example/mcp\n")
        self.write_token()
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, 0)
        self.assertIn("endpoint: https://file.example/mcp", out)

    def test_the_hook_without_an_endpoint_starts_no_worker_and_reports_the_reason(self):
        server = self.unconfigured_server()
        self.write_token()
        path = self.write_memory()
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual(code, 0)
        msg = self.context_of(out)
        self.assertIn("Memory sync to the notes vault failed", msg)
        self.assertHint(msg)
        self.assertIn(EXPECTED_VAULT, msg)
        self.assertIn('python3 "%s" push' % os.path.abspath(SCRIPT), msg)
        self.assertEqual(self.popen.call_count, 0)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.requests, [])
        log = self.sync_log()
        self.assertIn("ERROR sync failed: notes MCP endpoint is not configured", log)
        self.assertIn(EXPECTED_VAULT, log)

    def test_a_worker_without_an_endpoint_fails_before_haiku(self):
        server = self.unconfigured_server()
        self.write_token()
        code, out, err = self.run_cli(["worker", self.write_memory()])
        self.assertEqual(code, 1)
        log = self.sync_log()
        self.assertIn("ERROR sync failed: notes MCP endpoint is not configured", log)
        self.assertIn(EXPECTED_VAULT, log)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual((server.state.requests, server.state.writes), ([], []))

    def test_push_without_an_endpoint_fails_before_haiku(self):
        server = self.unconfigured_server()
        self.write_token()
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 1)
        self.assertIn("push failed: notes MCP endpoint is not configured", err)
        self.assertHint(err)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual((server.state.requests, server.state.writes), ([], []))

    def test_sync_all_without_an_endpoint_fails_before_haiku(self):
        server = self.unconfigured_server()
        self.write_token()
        self.write_memory()
        code, out, err = self.run_cli(["sync-all"])
        self.assertEqual(code, 1)
        self.assertHint(out)
        self.assertIn("FAIL: notes MCP endpoint is not configured", out)
        self.assertNotIn("authentication problem", out)
        self.assertIn("0 mirrored, 1 failed, 0 skipped, 0 blocked", out)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual((server.state.requests, server.state.writes), ([], []))

    def test_a_token_refresh_without_an_endpoint_fails_and_sends_no_request(self):
        server = self.unconfigured_server()
        self.write_token(access="at-old", expires_in=-10)
        with self.assertRaises(nm.AuthError) as raised:
            nm.refresh_access_token(nm.load_token(), nm.Budget(5))
        self.assertIn("token refresh failed", str(raised.exception))
        with self.assertRaises(nm.EndpointError):
            nm.vault_write_with_auth("Memory/Claude Code/Notes Skill/p.md", "body")
        self.assertEqual((server.state.requests, server.state.refresh_hits), ([], []))

    # commands that need no endpoint

    def test_scan_and_sync_all_dry_run_need_no_endpoint(self):
        self.write_memory()
        with mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            code, out, err = self.run_cli(["scan"])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("clean: " + EXPECTED_VAULT, out)
            code, out, err = self.run_cli(["sync-all", "--dry-run"])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("plan: " + EXPECTED_VAULT, out)
            self.assertIn("1 planned, 0 failed, 0 skipped", out)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(os.path.exists(self.state_dir))

    def test_summarize_print_needs_no_endpoint(self):
        with mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            code, out, err = self.run_cli(["summarize", self.write_memory(), "--print"])
        self.assertEqual(code, 0, err)
        self.assertIn("Wants clean and compact UI", out)
        self.assertEqual(len(self.claude_calls()), 1)


# --------------------------------------------------------------------------- secret gate (synthetic secrets only)

FAKE_PW = "Zq8vK2mXw9Lp"  # synthetic; never a real credential
TOKEN_TAIL = "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6q7R8"

SECRET_POSITIVES = {
    "private key": [
        "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\n",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN EC PRIVATE KEY-----",
    ],
    "certificate": ["-----BEGIN CERTIFICATE-----\nMIID\n-----END CERTIFICATE-----"],
    "PEM block": ["-----BEGIN DH PARAMETERS-----"],
    "credential URL": [
        "postgres://appuser:%s@db.internal:5432/app" % FAKE_PW,
        "mysql://root2:%s@10.0.0.5/db" % FAKE_PW,
        "mongodb+srv://u1:%s@cluster0.example.net/x" % FAKE_PW,
        "mongodb://u1:%s@h:27017" % FAKE_PW,
        "redis://:%s@cache:6379/0" % FAKE_PW,
        "amqp://guest9:%s@mq/v" % FAKE_PW,
        "https://bob:%s@example.com/x" % FAKE_PW,
        "http://bob:%s@example.com" % FAKE_PW,
        "ftp://bob:%s@ftp.example.com" % FAKE_PW,
        "smtp://mailer:%s@smtp.example.com:587" % FAKE_PW,
        "postgres://user:pass@host/db",
        "https://user:***@example.com/",  # a masked password still shows a credential URL
        "https://user:...@example.com/",
        "https://...@example.com/",
        "https://ABCDEFGH12345678abcd@o1.ingest.example.io/12",  # token as user info
        "user:%s@tcp(db:3306)/app" % FAKE_PW,
    ],
    "credential assignment": [
        "password: Xk29fj3kd9Zs",
        "Password: Xk29fj3kd9Zs",
        "PASSWORD=%s" % FAKE_PW,
        "DB_PASSWORD=%s" % FAKE_PW,
        "POSTGRES_PASSWORD=%s" % FAKE_PW,
        '"password": "%s"' % FAKE_PW,
        '"api_key": "q7Wm3Zp0Rt5Yb1Nc"',
        "apikey = 'q7Wm3Zp0Rt5Yb1Nc'",
        "api-key: q7Wm3Zp0Rt5Yb1Nc",
        "x-api-key: q7Wm3Zp0Rt5Yb1Nc",
        "client_secret = f93jd02kd93jf02k",
        "token: abcd1234efgh",
        "TOKEN=abcd1234efgh5678",
        "passwd=%s" % FAKE_PW,
        "pwd=%s" % FAKE_PW,
        "pass: %s" % FAKE_PW,
        "access_key=%s" % FAKE_PW,
        "private_key: %s" % FAKE_PW,
        "secret: %s" % FAKE_PW,
        "SECRET_KEY=%s" % FAKE_PW,
        "auth: %s" % FAKE_PW,
        "auth=%s" % FAKE_PW,
        "- **Password**: `%s`" % FAKE_PW,
        "| Password | %s |" % FAKE_PW,
        "the password is %s" % FAKE_PW,
        "password %s" % FAKE_PW,
        "token %s" % FAKE_PW,
        "export API_TOKEN=%s" % FAKE_PW,
        "-e DB_PASS=%s" % FAKE_PW,
        "kata sandi: %s" % FAKE_PW,
    ],
    "credential CLI flag": [
        "mysql -u app -pSecret123!x",
        "mysql -u app -p'quoted-secret'",
        "tool --password hunter2hunter2",
        "tool --password=%s" % FAKE_PW,
        "tool --token %s" % FAKE_PW,
        "sshpass -p '%s' ssh host" % FAKE_PW,
        "curl -u admin:%s https://x" % FAKE_PW,
    ],
    "GitHub token": [
        "ghp_" + TOKEN_TAIL,
        "gho_" + TOKEN_TAIL,
        "ghs_" + TOKEN_TAIL,
        "github_pat_" + "11ABCDEFG0aBcDeFgHiJkL" + "_mNoPqRsTuVwXyZ0123456789",
    ],
    "API key (sk-)": [
        "sk-ant-" + "api03-aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW",
        "sk-proj-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW",
        "sk-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW",
    ],
    "Slack token": ["xox%s-" % c + "1234567890-abcdefghij" for c in "abpr"],
    "AWS access key": ["AKIA" + "IOSFODNN7EXAMPLE"],
    "Google API key": ["AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"],
    "JWT": [
        "eyJhbGciOiJIUzI1NiJ9"
        + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        + ".dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    ],
    "bearer token": [
        "Authorization: Bearer " + "abc123def456ghi789jkl",
        "Bearer " + "a1b2c3d4e5f6g7h8",
        "Authorization: Basic " + "dXNlcjpwYXNzd29yZDEyMw==",
    ],
    "webhook URL": [
        "https://hooks.slack.com/services/"
        + "T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX",
        "https://discord.com/api/webhooks/" + "123456789012345678/abcDEF_ghi-JKL",
    ],
    "Telegram bot token": ["123456789:" + "AAFabcdefghijklmnopqrstuvwxyz012345"],
    "key/token blob": [
        "API key: "
        + "0123456789abcdef0123456789abcdef",  # 32 hex on a line that says key
        "the token ("
        + "Zq8vK2mXw9LpR4sT6uV8wX0yA2bC4dE6fG8h"
        + ") expires",  # base64-like
    ],
}

NOT_SECRETS = [
    # prose that merely mentions the words
    "the password field is required",
    "token refresh runs every hour",
    "rotate the token regularly",
    "password management",
    "Auth: Better-Auth with Google",
    "auth: JWT-based",
    "Auth: NextAuth.js",
    "password: required",
    "secret: optional",
    "token: generated",
    "Bearer token authentication for the API",
    "see the access_token refresh flow",
    "OAuth tokens are stored encrypted",
    "key: value",
    "The author: Jane Doe-Smith",
    "pass=someIdentifier",
    # placeholders and references
    "password: <redacted>",
    "password: ***",
    "password: [redacted]",
    "token: ${TOKEN}",
    "API_KEY=$API_KEY",
    "password=changeme",
    "secret: example-secret-value",
    "token: xxxxxxxxxxxx",
    "api_key: ...",
    "api_key: your_api_key_here",
    "password: password",
    "password=process.env.DB_PASSWORD",
    "password = os.environ['DB_PASSWORD']",
    "token = get_token(request)",
    "password=SOME9_PROXY_PASSWORD",
    "Authorization: Bearer $TOKEN",
    "Authorization: Bearer <token>",
    "curl -u user:password https://x",
    "postgres://user:<password>@host/db",
    "postgres://user:${DB_PASS}@host/db",
    # URLs, git remotes and flags that carry no credential
    "git@github.com:org/repo.git",
    "ssh://git@github.com/org/repo",
    "https://example.com/docs",
    "https://example.com:8080/path",
    "token_endpoint: https://x.example/token",
    "docker run -p 8080:80 image",
    "docker run -p8080:80 image",
    "find . -print0 -prune",
    "mysql -p 3306",
    "PWD=/home/user",
    # file names, versions, times
    "package.json notes_mcp.py v1.2.3 12:30",
    "authored: 2026-12-04T10:20:30",
    "- `sk-learn-pipeline-example` is fine",
    "-----BEGIN not a pem",
]


class SecretGateTests(unittest.TestCase):
    def test_every_secret_category_is_found(self):
        for category, samples in SECRET_POSITIVES.items():
            for text in samples:
                with self.subTest(category=category, text=text[:30]):
                    self.assertEqual(nm.find_secret_category(text), category)

    def test_prose_placeholders_and_plain_urls_pass(self):
        for text in NOT_SECRETS:
            with self.subTest(text=text):
                self.assertIsNone(nm.find_secret_category(text))

    def test_a_secret_is_found_anywhere_in_a_longer_note(self):
        note = (
            "---\nname: n\n---\n\nLine one.\n\n```sh\nexport DB_PASSWORD=%s\n```\n\nEnd.\n"
            % FAKE_PW
        )
        self.assertEqual(nm.find_secret_category(note), "credential assignment")

    def test_the_label_never_contains_the_secret(self):
        labels = set(SECRET_POSITIVES)
        for samples in SECRET_POSITIVES.values():
            for text in samples:
                self.assertIn(nm.find_secret_category(text), labels)
        err = nm.BlockedError("private key", "Memory/x.md")
        self.assertEqual(str(err), "private key")

    def test_blocked_message_wording(self):
        self.assertEqual(
            nm.blocked_message("private key"),
            "Memory file not mirrored to the notes vault: it contains a private key. "
            "Secrets are never synced. Remove the secret from the memory file to have it mirrored.",
        )
        self.assertEqual(nm.with_article("AWS access key"), "an AWS access key")
        self.assertEqual(
            nm.with_article("credential assignment"), "a credential assignment"
        )
        self.assertEqual(nm.with_article("API key (sk-)"), "an API key (sk-)")

    def test_convert_memory_refuses_a_file_with_a_secret(self):
        text = "---\nname: n\n---\nDB_PASSWORD=%s\n" % FAKE_PW
        with self.assertRaises(nm.BlockedError) as ctx:
            nm.convert_memory(text, "n", "Notes Skill", "2026-12-04")
        self.assertEqual(ctx.exception.category, "credential assignment")
        self.assertNotIn(FAKE_PW, str(ctx.exception))

    def test_scrub_still_removes_bearer_tokens_from_logs(self):
        self.assertNotIn("abc.def-123", nm.scrub("Authorization: Bearer abc.def-123"))
        self.assertNotIn("abc.def-123", nm.scrub("got Bearer abc.def-123 here"))


# --------------------------------------------------------------------------- inline redaction

REDACTION_CASES = [
    # IPv4: all four-part addresses, with port or CIDR; loopback and 0.0.0.0 too (they reveal nothing,
    # but a uniform rule keeps the vault free of IP literals). Three-part versions are left alone.
    ("host 10.0.0.5 up", "host [ip] up"),
    ("203.0.113.7:8080/x", "[ip]/x"),
    ("net 192.168.1.0/24 ok", "net [ip] ok"),
    ("bind 0.0.0.0 and 127.0.0.1", "bind [ip] and [ip]"),
    ("v1.2.3", "v1.2.3"),
    ("version 1.2.3", "version 1.2.3"),
    ("v1.2.3.4", "v1.2.3.4"),
    ("300.1.1.1", "300.1.1.1"),
    ("1.2.3.4.5", "1.2.3.4.5"),
    ("range 203.0.113.7-63 up", "range [ip]-63 up"),
    ("10.0.0.5-10.0.0.9", "[ip]-[ip]"),
    ("v1.2.3.4-rc1", "v1.2.3.4-rc1"),
    ("2026.12.04", "2026.12.04"),
    # IPv6, full and compressed; not "::", times or MAC addresses
    ("addr 2001:db8::1 end", "addr [ip] end"),
    ("fe80::1%eth0", "[ip]"),
    ("loop ::1.", "loop [ip]."),
    ("2001:0db8:0000:0000:0000:0000:0000:0001", "[ip]"),
    ("::ffff:192.0.2.1", "[ip]"),
    ("[2001:db8::1]:8080", "[[ip]]:8080"),
    ("::", "::"),
    ("at 12:30 and 12:30:45", "at 12:30 and 12:30:45"),
    ("aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff"),
    ("std::vector and a::b", "std::vector and a::b"),
    # emails
    ("mail ops@example.com now", "mail [email] now"),
    ("git@github.com:org/repo.git", "[email]:org/repo.git"),
    ("@types/node pkg@1.2.3 @handle", "@types/node pkg@1.2.3 @handle"),
    # domains and URLs
    ("api.example.com", "[domain]"),
    ("docs.example.co.uk", "[domain]"),
    ("my_host.example.com", "[domain]"),
    ("db.prod.internal", "[domain]"),
    ("see example.com/path/x.", "see [domain]"),
    ("https://example.com/path?id=123", "[url]"),
    ("(https://example.com/a)", "([url])"),
    ("[doc](https://example.com/a)", "[doc]([url])"),
    ("http://localhost:3000/api", "[url]"),
    (
        "notes_mcp.py package.json README.md index.ts Cargo.lock docker-compose.yml",
        "notes_mcp.py package.json README.md index.ts Cargo.lock docker-compose.yml",
    ),
    ("app.dev.js libssl.so.1.1 config.in.py", "app.dev.js libssl.so.1.1 config.in.py"),
    ("[[example.com notes]] and example.com", "[[example.com notes]] and [domain]"),
    ("Done.So next", "Done.So next"),
    # absolute paths keep only the last component
    ("/home/alice/project/src/main.py", "[path]/main.py"),
    ("/root/.ssh/config", "[path]/config"),
    ("/Users/bob/Library/x.txt", "[path]/x.txt"),
    ("run /opt/app/bin/run now", "run [path]/run now"),
    ("/srv/www/site", "[path]/site"),
    ("/var/log/syslog", "[path]/syslog"),
    ("/etc/nginx/nginx.conf", "[path]/nginx.conf"),
    ("/mnt/data/backup.tar", "[path]/backup.tar"),
    ("/data/db/dump.sql", "[path]/dump.sql"),
    ("C:\\Users\\bob\\notes.txt", "[path]/notes.txt"),
    ("~/work/repo/file.py", "[path]/file.py"),
    ("see /etc/hosts.", "see [path]/hosts."),
    ("`/var/www/mysite.com/`", "`[path]/[domain]`"),
    ("scp host:/home/u/f.txt .", "scp host:[path]/f.txt ."),
    (
        "/api/v1/users src/app/main.py ./scripts/run.sh ~ ~/",
        "/api/v1/users src/app/main.py ./scripts/run.sh ~ ~/",
    ),
    ("-Users-alice-Downloads-x", "[path]"),
    # ids: UUIDs, numbers of 10+ digits, 21-character random ids, 32+ hex; not dates or identifiers
    ("id 550e8400-e29b-41d4-a716-446655440000", "id [id]"),
    ("chat 1234567890123", "chat [id]"),
    (
        "stamp 20261204153000 date 20261204 n 12345",
        "stamp 20261204153000 date 20261204 n 12345",
    ),
    ("composeId AbC9dEf2GhI4jKl6MnO8p ok", "composeId [id] ok"),
    ("getUserByIdFromCacheOnce1", "getUserByIdFromCacheOnce1"),
    ("hash 0123456789abcdef0123456789abcdef!", "hash [id]!"),
]


class RedactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(
            os.environ,
            {"HOME": os.path.join(tmp, "home"), "NOTES_MCP_HOME": os.path.join(tmp, "state")},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        isolate_account_terms(self)

    def test_cases(self):
        for src, want in REDACTION_CASES:
            with self.subTest(src=src):
                self.assertEqual(nm.redact_text(src)[0], want)

    def test_redaction_is_idempotent(self):
        for src, _ in REDACTION_CASES:
            once = nm.redact_text(src)[0]
            with self.subTest(src=src):
                self.assertEqual(
                    nm.redact_text(once), (once, dict.fromkeys(nm.REDACT_KINDS, 0))
                )

    def test_counts_per_kind(self):
        text = (
            "ops@example.com 10.0.0.5 and 203.0.113.7:8080 at https://a.example.com/x "
            "b.example.org /home/u/f.py ~/g.py 550e8400-e29b-41d4-a716-446655440000"
        )
        out, counts = nm.redact_text(text)
        self.assertEqual(
            counts,
            {"ip": 2, "email": 1, "domain": 2, "path": 2, "id": 1, "account": 0},
        )
        self.assertEqual(
            out, "[email] [ip] and [ip] at [url] [domain] [path]/f.py [path]/g.py [id]"
        )

    def test_wikilinks_are_left_alone_but_their_surroundings_are_not(self):
        text = "see [[notes on 10.0.0.5]] and 10.0.0.6 plus [[a.example.com]] b.example.com"
        self.assertEqual(
            nm.redact_text(text)[0],
            "see [[notes on 10.0.0.5]] and [ip] plus [[a.example.com]] [domain]",
        )

    def test_fenced_code_blocks_are_redacted_too(self):
        text = "```sh\nssh root@203.0.113.7 -i ~/.ssh/key.pem\ncurl https://x.example.com/a\n```\n"
        self.assertEqual(
            nm.redact_text(text)[0],
            "```sh\nssh root@[ip] -i [path]/key.pem\ncurl [url]\n```\n",
        )

    def test_other_users_home_directories_are_reduced_to_the_last_component(self):
        out = nm.redact_text("/home/alice/a/b.py /Users/bob/c/d.py /root/e.py")[0]
        self.assertEqual(out, "[path]/b.py [path]/d.py [path]/e.py")

    def test_the_redaction_budget_is_linear_enough_for_a_large_note(self):
        text = ("word " * 40 + "10.0.0.1 a.example.com /home/u/x.py\n") * 2000
        started = time.monotonic()
        out, counts = nm.redact_text(text)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(counts["ip"], 2000)


REDACT_TEXT = (
    "---\n"
    "name: net-notes\n"
    "description: Reach ops@example.com on 10.0.0.5\n"
    "metadata:\n"
    "  type: reference\n"
    "---\n"
    "\n"
    "Panel https://panel.example.com/admin runs on 203.0.113.7:8080.\n"
    "Script /home/alice/app/run.sh and session 550e8400-e29b-41d4-a716-446655440000.\n"
    "\n"
    "```sh\n"
    "ssh root@203.0.113.7 -i ~/.ssh/key.pem\n"
    "```\n"
    "\n"
    "Keep package.json, notes_mcp.py, v1.2.3 and 12:30. See [[example.com notes]].\n"
)
REDACT_COUNTS = {"ip": 3, "email": 1, "domain": 1, "path": 2, "id": 1, "account": 0}
SECRET_TEXT = (
    "---\n"
    "name: infra-notes\n"
    "description: server notes\n"
    "metadata:\n"
    "  type: reference\n"
    "---\n"
    "\n"
    "DB: postgres://appuser:%s@db.internal:5432/app\n" % FAKE_PW
)
CLEAN_TEXT = "---\nname: clean-note\ndescription: plain\n---\nNothing sensitive here.\n"

NET_VAULT = "Memory/Claude Code/Notes Skill/net-notes.md"
INFRA_VAULT = "Memory/Claude Code/Notes Skill/infra-notes.md"
CLEAN_VAULT = "Memory/Claude Code/Notes Skill/clean-note.md"
BLOCKED_TEXT = nm.blocked_message("credential URL")
SENSITIVE_LEFTOVERS = (
    "203.0.113.7",
    "10.0.0.5",
    "ops@example.com",
    "panel.example.com",
    "/home/alice",
    "550e8400",
)


class RedactedNoteTests(EnvTestCase):
    def test_note_is_marked_redacted_and_summary_and_body_are_redacted(self):
        out, counts = nm.convert_memory_counted(
            REDACT_TEXT, "net_notes", "Notes Skill", "2026-12-04"
        )
        self.assertEqual(counts, REDACT_COUNTS)
        meta, body = nm.parse_frontmatter(out)
        self.assertEqual(meta["redacted"], "true")
        self.assertEqual(meta["summary"], "Reach [email] on [ip]")
        self.assertIn("Panel [url] runs on [ip].", body)
        self.assertIn("Script [path]/run.sh and session [id].", body)
        self.assertIn("ssh root@[ip] -i [path]/key.pem", body)
        self.assertIn(
            "Keep package.json, notes_mcp.py, v1.2.3 and 12:30. See [[example.com notes]].",
            body,
        )
        for leftover in SENSITIVE_LEFTOVERS:
            self.assertNotIn(leftover, out)

    def test_every_note_carries_redacted_true_even_when_nothing_was_replaced(self):
        out = nm.convert_memory(CLEAN_TEXT, "clean_note", "Notes Skill", "2026-12-04")
        self.assertIn("\nredacted: true\n", out)
        self.assertEqual(
            nm.convert_memory_counted(CLEAN_TEXT, "c", "P", "2026-12-04")[1],
            dict.fromkeys(nm.REDACT_KINDS, 0),
        )

    def test_the_memory_name_is_redacted_before_it_reaches_the_path_and_heading(self):
        text = "---\nname: server 203.0.113.7 notes\n---\nbody\n"
        path = self.write_memory("srv.md", text)
        ref = nm.classify_memory_path(path)
        vault_path, content = nm.build_note(path, ref, self.proj)
        self.assertNotIn("203.0.113.7", vault_path + content)
        self.assertEqual(
            vault_path, "Memory/Claude Code/Notes Skill/server ip notes.md"
        )

    def test_blocked_file_path_does_not_leak_a_secret_held_in_the_name(self):
        text = "---\nname: ghp_%s\n---\nbody\n" % TOKEN_TAIL
        path = self.write_memory("named_by_token.md", text)
        note = nm.analyze_note(path, nm.classify_memory_path(path), self.proj)
        self.assertEqual(note.category, "GitHub token")
        self.assertIsNone(note.content)
        self.assertNotIn(TOKEN_TAIL, note.vault_path)
        self.assertTrue(note.vault_path.endswith("/named_by_token.md"))

    def test_build_note_raises_blocked_error_with_the_category_and_vault_path(self):
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = LEAK_SECRET_LINE
        path = self.write_memory("infra_notes.md", LEAK_TEXT)
        with self.assertRaises(nm.BlockedError) as ctx:
            nm.build_note(path, nm.classify_memory_path(path), self.proj)
        self.assertEqual(ctx.exception.category, LEAK_SECRET_CATEGORY)
        self.assertEqual(ctx.exception.vault_path, INFRA_VAULT)
        self.assertNotIn(FAKE_PW, str(ctx.exception))

    def test_ips_emails_urls_paths_and_ids_in_the_output_are_redacted_before_the_write(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = (
            "Server di 203.0.113.7, kontak ops@example.com, panel https://panel.example.com/admin, "
            "skrip /home/alice/app/run.sh, sesi 550e8400-e29b-41d4-a716-446655440000."
        )
        path = self.write_memory(
            "net_notes.md", "---\nname: net-notes\n---\nCatatan jaringan @@leak@@\n"
        )
        log = self.run_worker(path)
        self.assertIn("OK mirrored " + NET_VAULT, log)
        write = server.state.writes[0]
        self.assertEqual(write["path"], NET_VAULT)
        self.assertIn(
            "Server di [ip], kontak [email], panel [url] skrip [path]/run.sh, sesi [id].",
            write["content"],
        )
        for leftover in SENSITIVE_LEFTOVERS:
            self.assertNotIn(leftover, write["path"] + write["content"])
        self.assertIn("\nredacted: true\n", write["content"])
        self.assertIn("\nsummarized_by: haiku\n", write["content"])

    def test_the_summary_field_is_redacted_too(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "Hubungi ops@example.com di 10.0.0.5.",
                "body": "## Ringkasan\n\nSkrip ada di /home/alice/app/run.sh. Lihat [[example.com notes]].\n",
            }
        )
        code, out, err = self.run_cli(["push", self.write_memory("net_notes.md", REDACT_TEXT)])
        self.assertEqual(code, 0, err)
        content = server.state.writes[0]["content"]
        self.assertIn('summary: "Hubungi [email] di [ip]."', content)
        self.assertIn("Skrip ada di [path]/run.sh.", content)
        self.assertIn("[[example.com notes]]", content)  # wikilink text is left alone


# --------------------------------------------------------------------------- the gate on Haiku's output

LEAK_SECRET_LINE = "DB_PASSWORD=%s" % FAKE_PW
LEAK_SECRET_CATEGORY = "credential assignment"
# A memory whose fake summary carries FAKE_CLAUDE_LEAK_LINE (the marker makes the fake claude leak).
LEAK_TEXT = (
    "---\n"
    "name: infra-notes\n"
    "description: server notes\n"
    "metadata:\n"
    "  type: reference\n"
    "---\n"
    "\n"
    "Staging server notes @@leak@@\n"
)
CLEAN_OUTPUT = json.dumps(
    {
        "summary": "Catatan akses database aplikasi.",
        "body": "## Ringkasan\n\nDatabase aplikasi memakai akun khusus. Kredensial tidak dicatat di sini.\n",
    }
)


class BlockedFlowTests(EnvTestCase):
    """The secret gate runs on what Haiku returns. A blocked note is never written."""

    def no_network(self):
        patcher = mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def leaky(self, line=LEAK_SECRET_LINE, name="infra_notes.md", sub=None):
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = line
        return self.write_memory(name, LEAK_TEXT, sub=sub)

    def test_worker_blocks_a_secret_in_the_output_and_never_touches_the_network(self):
        server = self.start_server()
        self.write_token()
        log = self.run_worker(self.leaky(sub="area"))
        self.assertIn(
            "WARN blocked area/infra_notes.md: contains " + LEAK_SECRET_CATEGORY, log
        )
        self.assertNotIn(FAKE_PW, log)
        self.assertEqual(server.state.requests, [])
        self.assertEqual(server.state.writes, [])
        self.assertEqual(len(self.claude_calls()), 1)  # Haiku ran; only its output was refused

    def test_the_hook_does_not_judge_a_file_it_only_queues(self):
        self.start_server()
        self.write_token()
        code, out = self.run_hook(self.hook_payload(self.leaky()))
        self.assertEqual(self.context_of(out), QUEUED % INFRA_VAULT)
        self.assertEqual(self.claude_calls(), [])

    def test_push_of_a_blocked_note_exits_3_with_the_blocked_message(self):
        self.no_network()
        self.write_token()
        code, out, err = self.run_cli(["push", self.leaky()])
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertEqual(err, nm.blocked_message(LEAK_SECRET_CATEGORY) + "\n")
        self.assertNotIn(FAKE_PW, out + err)
        self.assertIn("WARN blocked infra_notes.md: contains", self.sync_log())

    def test_the_gate_covers_each_secret_category_in_the_output(self):
        self.no_network()
        self.write_token()
        path = self.write_memory("cat_note.md", LEAK_TEXT)
        for category, samples in SECRET_POSITIVES.items():
            os.environ["FAKE_CLAUDE_LEAK_LINE"] = samples[0]
            with self.subTest(category=category):
                code, out, err = self.run_cli(["push", path])
                self.assertEqual(code, 3, err)
                self.assertEqual(err, nm.blocked_message(category) + "\n")

    def test_a_secret_in_the_summary_field_blocks_too(self):
        self.no_network()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {"summary": "Token ghp_%s dipakai." % TOKEN_TAIL, "body": "## Ringkasan\n\nIsi.\n"}
        )
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 3)
        self.assertEqual(err, nm.blocked_message("GitHub token") + "\n")

    def test_a_secret_in_the_memory_type_is_caught_by_the_final_gate(self):
        text = "---\nname: n\nmetadata:\n  type: ghp_%s\n---\nbody\n" % TOKEN_TAIL
        path = self.write_memory("typed.md", text)
        note = nm.summarize_note(path, nm.classify_memory_path(path), self.proj)
        self.assertEqual(note.category, "GitHub token")
        self.assertIsNone(note.content)

    def test_a_flagged_source_is_summarized_and_mirrored_without_its_secret(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = CLEAN_OUTPUT
        path = self.write_memory("infra_notes.md", SECRET_TEXT)
        code, out, err = self.run_cli(["push", path])
        self.assertEqual(code, 0, err)
        self.assertEqual(server.state.writes[0]["path"], INFRA_VAULT)
        for leaked in (FAKE_PW, "appuser", "db.internal", "postgres://"):
            self.assertNotIn(leaked, server.state.writes[0]["content"])
        # Haiku got the raw text; the verdict that counts is on its output.
        self.assertIn(FAKE_PW, self.claude_calls()[0]["stdin"])
        self.assertIn(
            "WARN source infra_notes.md holds a credential URL", self.sync_log()
        )
        self.assertNotIn(FAKE_PW, self.sync_log())

    def test_a_secret_in_the_memory_name_does_not_reach_the_vault_path(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory(
            "named_by_token.md", "---\nname: ghp_%s\n---\nplain\n" % TOKEN_TAIL
        )
        code, out, err = self.run_cli(["push", path])
        self.assertEqual(code, 0, err)
        write = server.state.writes[0]
        self.assertTrue(write["path"].endswith("/named_by_token.md"))
        self.assertNotIn(TOKEN_TAIL, write["path"] + write["content"] + out + self.sync_log())

    def test_the_hook_with_no_login_never_spends_a_haiku_call(self):
        self.no_network()
        path = self.leaky()
        code, out = self.run_hook(self.hook_payload(path))
        self.assertIn("not logged in", self.context_of(out))
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.popen.call_count, 0)

    def populate(self):
        self.write_memory("clean_note.md", CLEAN_TEXT)
        self.write_memory("net_notes.md", REDACT_TEXT)
        self.leaky()

    def test_sync_all_counts_blocked_notes_and_continues(self):
        server = self.start_server()
        self.write_token()
        self.populate()
        code, out, _ = self.run_cli(["sync-all", "--jobs", "2"])
        self.assertEqual(code, 0, out)
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes),
            sorted([CLEAN_VAULT, NET_VAULT]),
        )
        self.assertIn("blocked (%s): %s" % (LEAK_SECRET_CATEGORY, INFRA_VAULT), out)
        self.assertIn("2 mirrored, 0 failed, 0 skipped, 1 blocked", out)
        self.assertNotIn(FAKE_PW, out + self.sync_log())
        for write in server.state.writes:
            self.assertIn("\nredacted: true\n", write["content"])
            for leftover in SENSITIVE_LEFTOVERS:
                self.assertNotIn(leftover, write["content"])

    def test_sync_all_dry_run_marks_flagged_sources_and_makes_no_call(self):
        self.no_network()
        self.write_memory("clean_note.md", CLEAN_TEXT)
        self.write_memory("infra_notes.md", SECRET_TEXT)
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertIn("plan: " + CLEAN_VAULT, lines)
        self.assertIn("plan (source flagged: credential URL): " + INFRA_VAULT, lines)
        self.assertIn("2 planned, 0 failed, 0 skipped, 0 blocked", out)
        self.assertNotIn(FAKE_PW, out)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(os.path.exists(self.state_dir))

    def test_a_flagged_source_still_reserves_its_vault_path(self):
        self.no_network()
        self.write_memory("a_first.md", SECRET_TEXT.replace("infra-notes", "shared"))
        self.write_memory("b_second.md", CLEAN_TEXT.replace("clean-note", "shared"))
        code, out, _ = self.run_cli(["sync-all", "--dry-run"])
        self.assertIn("plan (source flagged: credential URL): Memory/Claude Code/Notes Skill/shared.md", out)
        self.assertIn("1 planned, 0 failed, 1 skipped, 0 blocked", out)


class ScanTests(EnvTestCase):
    def populate(self):
        self.write_memory("clean_note.md", CLEAN_TEXT)
        self.write_memory("net_notes.md", REDACT_TEXT)
        self.write_memory("infra_notes.md", SECRET_TEXT)
        self.write_memory("MEMORY.md", "- index\n")

    def test_scan_reports_blocked_redacted_and_clean_without_network_or_state(self):
        with mock.patch.object(
            nm, "http_request", side_effect=AssertionError("network used")
        ):
            self.populate()
            code, out, err = self.run_cli(["scan"])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn("clean: " + CLEAN_VAULT, lines)
        self.assertIn(
            "redacted (8 replacements: ip=3 email=1 domain=1 path=2 id=1 account=0): "
            + NET_VAULT,
            lines,
        )
        self.assertIn("blocked (credential URL): " + INFRA_VAULT, lines)
        self.assertIn("3 files: 1 clean, 1 redacted, 1 blocked, 0 failed", lines)
        self.assertIn("blocked categories: credential URL=1", lines)
        self.assertIn(
            "replacements: ip=3 email=1 domain=1 path=2 id=1 account=0", lines
        )
        self.assertNotIn("MEMORY", out)
        self.assertFalse(os.path.exists(self.state_dir))

    def test_scan_never_prints_matched_text(self):
        self.populate()
        self.write_memory(
            "tokens.md",
            "---\nname: tokens\n---\nghp_%s and password: %s\n" % (TOKEN_TAIL, FAKE_PW),
        )
        code, out, err = self.run_cli(["scan"])
        for leftover in SENSITIVE_LEFTOVERS + (FAKE_PW, TOKEN_TAIL, "appuser"):
            self.assertNotIn(leftover, out + err)

    def test_scan_takes_a_config_dir_and_accepts_any_directory_name(self):
        del os.environ["CLAUDE_CONFIG_DIR"]
        other = os.path.join(self.tmp, "elsewhere")
        mem = os.path.join(other, "memory")
        os.makedirs(mem)
        with open(os.path.join(mem, "one.md"), "w") as f:
            f.write(CLEAN_TEXT)
        code, out, _ = self.run_cli(["scan", "--config-dir", other])
        self.assertEqual(code, 0)
        self.assertIn("clean: Memory/Claude Code/_Global/clean-note.md", out)
        self.assertIn("1 files: 1 clean, 0 redacted, 0 blocked, 0 failed", out)

    def test_scan_reports_an_unreadable_file_as_a_failure(self):
        os.symlink(
            os.path.join(self.tmp, "does-not-exist"),
            os.path.join(self.mem_dir, "broken.md"),
        )
        code, out, _ = self.run_cli(["scan"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL broken.md:", out)
        self.assertIn("1 files: 0 clean, 0 redacted, 0 blocked, 1 failed", out)

    def test_scan_without_a_config_dir_fails_cleanly(self):
        del os.environ["CLAUDE_CONFIG_DIR"]
        os.environ["HOME"] = os.path.join(self.tmp, "empty-home")
        os.makedirs(os.environ["HOME"])
        code, out, err = self.run_cli(["scan"])
        self.assertEqual(code, 1)
        self.assertIn("no Claude Code config dir found", err)


class BlockedSubprocessTests(EnvTestCase):
    def run_script(self, args, stdin=""):
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, SCRIPT] + args,
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def test_hook_end_to_end_on_a_blocked_note(self):
        os.environ["NOTES_MCP_URL"] = (
            "http://127.0.0.1:1/mcp"  # a network call would fail loudly
        )
        self.write_token(endpoint="http://127.0.0.1:1/token")
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = LEAK_SECRET_LINE
        path = self.write_memory("infra_notes.md", LEAK_TEXT)
        proc = self.run_script(["hook"], json.dumps(self.hook_payload(path)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.context_of(proc.stdout), QUEUED % INFRA_VAULT)
        self.assertTrue(
            self.wait_for(lambda: "WARN blocked infra_notes.md" in self.sync_log())
        )
        log = self.sync_log()
        self.assertIn("contains " + LEAK_SECRET_CATEGORY, log)
        self.assertNotIn("network error", log)
        self.assertNotIn(FAKE_PW, proc.stdout + proc.stderr + log)

    def test_push_end_to_end_exits_3(self):
        self.write_token()
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = LEAK_SECRET_LINE
        path = self.write_memory("infra_notes.md", LEAK_TEXT)
        proc = self.run_script(["push", path])
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(proc.stderr, nm.blocked_message(LEAK_SECRET_CATEGORY) + "\n")

    def test_scan_end_to_end(self):
        self.write_memory("infra_notes.md", SECRET_TEXT)
        self.write_memory("net_notes.md", REDACT_TEXT)
        proc = self.run_script(["scan"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("blocked (credential URL): " + INFRA_VAULT, proc.stdout)
        self.assertIn("redacted (8 replacements:", proc.stdout)
        self.assertNotIn(FAKE_PW, proc.stdout)
        self.assertEqual(self.claude_calls(), [])


# --------------------------------------------------------------------------- the Haiku summarizer

GOOD_OUTPUT = json.dumps(
    {"summary": "Ringkasan singkat.", "body": "## Ringkasan\n\nIsi memori.\n"}
)


class ExtractJsonTests(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(nm._extract_summary_json(GOOD_OUTPUT), ("Ringkasan singkat.", "## Ringkasan\n\nIsi memori.\n"))

    def test_warning_lines_before_and_after_the_object_are_ignored(self):
        text = (
            "Warning: permission rule Bash(*) {is ignored} in settings\n"
            "(node:1) NoisyWarning: something\n" + GOOD_OUTPUT + "\nDone.\n"
        )
        self.assertEqual(nm._extract_summary_json(text)[0], "Ringkasan singkat.")

    def test_a_warning_that_is_valid_json_but_not_the_answer_is_skipped(self):
        text = '{"warning": "x", "level": 2}\n' + GOOD_OUTPUT
        self.assertEqual(nm._extract_summary_json(text)[0], "Ringkasan singkat.")

    def test_code_fence_and_chatter_around_the_object(self):
        text = "Berikut hasilnya:\n```json\n" + GOOD_OUTPUT + "\n```\nSemoga membantu."
        self.assertEqual(nm._extract_summary_json(text)[0], "Ringkasan singkat.")

    def test_braces_and_quotes_inside_the_strings(self):
        obj = {"summary": "Pakai {kurung} dan \"kutip\".", "body": "## Ringkasan\n\n`{a: 1}` ok.\n"}
        self.assertEqual(
            nm._extract_summary_json("noise {\n" + json.dumps(obj)), (obj["summary"], obj["body"])
        )

    def test_a_literal_line_break_inside_a_string_is_accepted(self):
        text = '{"summary": "Satu.", "body": "## Ringkasan\n\nDua.\n"}'
        self.assertEqual(nm._extract_summary_json(text), ("Satu.", "## Ringkasan\n\nDua.\n"))

    def test_unusable_text_gives_none(self):
        for text in (
            "",
            "no json here",
            "{",
            "{}",
            '{"summary": "x"}',
            '{"summary": 1, "body": "b"}',
            '{"summary": "s", "body": null}',
            "[1, 2, 3]",
            '{"summary": "s", "body": "unterminated',
        ):
            with self.subTest(text=text):
                self.assertIsNone(nm._extract_summary_json(text))


class SummarizerTests(EnvTestCase):
    def summarize(self, text=MEMORY_TEXT):
        return nm.summarize_memory(text, "sample-design-preferences", "Notes Skill")

    def test_command_line_working_directory_environment_and_input(self):
        result = self.summarize()
        self.assertEqual(result.summary, "Ringkasan Wants clean and compact UI.")
        (call,) = self.claude_calls()
        self.assertEqual(
            call["argv"][:-1],
            [
                "-p",
                "--model",
                "haiku",
                "--tools",
                "",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--disable-slash-commands",
                "--output-format",
                "text",
                "--system-prompt",
            ],
        )
        self.assertEqual(call["argv"][-1], nm.SUMMARY_PROMPT)
        self.assertEqual(call["cwd"], self.state_dir)  # no project CLAUDE.md is picked up
        self.assertEqual(call["child"], "1")
        stdin = call["stdin"]
        self.assertIn("Memory name: sample-design-preferences\n", stdin)
        self.assertIn("Project: Notes Skill\n", stdin)
        self.assertIn("Memory type: feedback\n", stdin)
        self.assertIn("<memory-file>\n" + MEMORY_TEXT + "\n</memory-file>", stdin)

    def test_the_parent_environment_is_not_marked_as_a_child(self):
        self.summarize()
        self.assertNotIn("NOTES_SYNC_CHILD", os.environ)

    def test_the_prompt_states_the_rules(self):
        for phrase in (
            "Indonesian",
            "em-dash",
            "[[wikilinks]]",
            "## Ringkasan",
            "## Detail",
            "## Keputusan & alasan",
            "## Pelajaran & gotcha",
            "## Preferensi kerja user",
            "IP addresses",
            "absolute file paths",
            "account names and handles",
            "Do not invent facts",
            "no frontmatter and no H1",
            '{"summary":',
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, nm.SUMMARY_PROMPT)

    def test_model_comes_from_the_environment(self):
        os.environ["NOTES_SYNC_MODEL"] = "claude-haiku-4-5"
        self.summarize()
        argv = self.claude_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-haiku-4-5")

    def test_warning_noise_around_the_json_is_ignored(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = (
            "Warning: permission rule Bash(*) {x} is shadowed\n" + GOOD_OUTPUT + "\n"
        )
        self.assertEqual(self.summarize().summary, "Ringkasan singkat.")
        self.assertEqual(len(self.claude_calls()), 1)

    def test_garbage_is_retried_once_and_then_fails(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = "Maaf, saya tidak bisa membantu."
        with self.assertRaises(nm.SyncError) as ctx:
            self.summarize()
        self.assertEqual(str(ctx.exception), "summarizer returned no usable output")
        self.assertEqual(len(self.claude_calls()), 2)

    def test_garbage_then_a_good_answer_succeeds_on_the_retry(self):
        seq = os.path.join(self.tmp, "seq.json")
        with open(seq, "w") as f:
            json.dump(["not json at all", GOOD_OUTPUT], f)
        os.environ["FAKE_CLAUDE_SEQ"] = seq
        self.assertEqual(self.summarize().summary, "Ringkasan singkat.")
        self.assertEqual(len(self.claude_calls()), 2)

    def test_empty_and_incomplete_answers_are_unusable(self):
        for output in (
            "",
            "   \n",
            '{"summary": "x"}',
            '{"summary": "", "body": "## Ringkasan"}',
            '{"summary": "s", "body": "  \\n "}',
            '{"summary": "s", "body": "# Judul saja"}',
            "[1, 2]",
        ):
            with self.subTest(output=output):
                os.environ["FAKE_CLAUDE_OUTPUT"] = output
                with self.assertRaises(nm.SyncError) as ctx:
                    self.summarize()
                self.assertEqual(
                    str(ctx.exception), "summarizer returned no usable output"
                )

    def test_a_failing_exit_is_retried_once_and_reported_with_its_code(self):
        os.environ["FAKE_CLAUDE_EXIT"] = "3"
        with self.assertRaises(nm.SyncError) as ctx:
            self.summarize()
        self.assertEqual(
            str(ctx.exception),
            "summarizer returned no usable output (exit 3: fake claude failure)",
        )
        self.assertEqual(len(self.claude_calls()), 2)
        self.assertNotIn("Wants clean", str(ctx.exception))

    def test_a_timeout_is_not_retried(self):
        os.environ["FAKE_CLAUDE_SLEEP"] = "30"
        started = time.monotonic()
        with mock.patch.object(nm, "SUMMARIZE_TIMEOUT", 0.5):
            with self.assertRaises(nm.SyncError) as ctx:
                self.summarize()
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("summarizer timed out after", str(ctx.exception))

    def test_an_unusable_claude_path_is_one_clear_error(self):
        os.environ["NOTES_SYNC_CLAUDE_BIN"] = os.path.join(self.tmp, "nope", "claude")
        with self.assertRaises(nm.SyncError) as ctx:
            self.summarize()
        self.assertIn("cannot run the claude CLI", str(ctx.exception))

    def test_no_claude_anywhere(self):
        with mock.patch.object(nm, "find_claude_bin", return_value=None):
            with self.assertRaises(nm.SyncError) as ctx:
                self.summarize()
        self.assertIn("claude CLI not found", str(ctx.exception))

    def test_output_is_normalized(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "  Satu — dua\n tiga.  ",
                "body": "---\ntype: memory\n---\n\n# Judul\n\n## Ringkasan\n\nA — b.\n\n- 10–20 detik\n",
            }
        )
        result = self.summarize()
        self.assertEqual(result.summary, "Satu, dua tiga.")
        self.assertEqual(result.body, "## Ringkasan\n\nA, b.\n\n- 10–20 detik")

    def test_a_leading_horizontal_rule_is_not_mistaken_for_frontmatter(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {"summary": "s", "body": "---\n\nisi penting\n\n---\n\n## Ringkasan\n\nx\n"}
        )
        self.assertIn("isi penting", self.summarize().body)


class ClaudeBinaryTests(EnvTestCase):
    def make_exe(self, path, executable=True):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, 0o755 if executable else 0o644)
        return path

    def setUp(self):
        EnvTestCase.setUp(self)
        os.environ.pop("NOTES_SYNC_CLAUDE_BIN")

    def test_the_documented_fallback_order(self):
        self.assertEqual(
            nm.CLAUDE_FALLBACK_PATHS,
            (
                "~/.local/bin/claude",
                "~/.claude/local/claude",
                "/opt/homebrew/bin/claude",
                "/usr/local/bin/claude",
            ),
        )

    def test_the_environment_variable_wins(self):
        os.environ["NOTES_SYNC_CLAUDE_BIN"] = "~/custom/claude"
        self.make_exe(os.path.join(self.home, ".local", "bin", "claude"))
        with mock.patch("shutil.which", return_value="/usr/bin/claude"):
            self.assertEqual(
                nm.find_claude_bin(), os.path.join(self.home, "custom", "claude")
            )

    def test_path_lookup_comes_before_the_fallback_locations(self):
        self.make_exe(os.path.join(self.home, ".local", "bin", "claude"))
        with mock.patch("shutil.which", return_value="/somewhere/bin/claude") as which:
            self.assertEqual(nm.find_claude_bin(), "/somewhere/bin/claude")
        which.assert_called_once_with("claude")

    def test_fallbacks_are_tried_in_order_and_must_be_executable(self):
        first = os.path.join(self.home, ".local", "bin", "claude")
        second = os.path.join(self.home, ".claude", "local", "claude")
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(nm.find_claude_bin())
            self.make_exe(second)
            self.assertEqual(nm.find_claude_bin(), second)
            self.make_exe(first, executable=False)  # not executable: skipped
            self.assertEqual(nm.find_claude_bin(), second)
            self.make_exe(first)
            self.assertEqual(nm.find_claude_bin(), first)

    def test_the_absolute_fallbacks_come_last(self):
        a = self.make_exe(os.path.join(self.tmp, "opt", "claude"))
        b = self.make_exe(os.path.join(self.tmp, "usr", "claude"))
        home_one = os.path.join(self.home, ".local", "bin", "claude")
        with mock.patch("shutil.which", return_value=None), mock.patch.object(
            nm, "CLAUDE_FALLBACK_PATHS", ("~/.local/bin/claude", a, b)
        ):
            self.assertEqual(nm.find_claude_bin(), a)
            os.unlink(a)
            self.assertEqual(nm.find_claude_bin(), b)
            self.make_exe(home_one)
            self.assertEqual(nm.find_claude_bin(), home_one)


class SummaryPipelineTests(EnvTestCase):
    def ref_for(self, path):
        return nm.classify_memory_path(path)

    def test_note_shape(self):
        path = self.write_memory()
        vault_path, content = nm.build_note(path, self.ref_for(path), self.proj)
        self.assertEqual(vault_path, EXPECTED_VAULT)
        self.assertEqual(
            content,
            expected_note(
                "Ringkasan Wants clean and compact UI.",
                "## Ringkasan\n\nCatatan: Wants clean and compact UI.\n",
                written=False,
            ),
        )

    def test_frontmatter_carries_redacted_true_and_the_model(self):
        os.environ["NOTES_SYNC_MODEL"] = "claude-haiku-4-5"
        path = self.write_memory()
        note = nm.summarize_note(path, self.ref_for(path), self.proj)
        meta, body = nm.parse_frontmatter(note.content)
        self.assertEqual(meta["redacted"], "true")
        self.assertEqual(meta["summarized_by"], "claude-haiku-4-5")
        self.assertEqual(meta["memory_type"], "feedback")
        self.assertEqual(meta["summary"], "Ringkasan Wants clean and compact UI.")
        self.assertTrue(body.startswith("# sample-design-preferences\n\n## Ringkasan\n"))
        keys = [ln.split(":")[0] for ln in note.content.split("---\n")[1].splitlines()]
        self.assertEqual(
            keys,
            ["type", "project", "category", "memory_type", "source", "redacted", "summarized_by", "tags", "summary", "updated"],
        )

    def test_wikilinks_are_kept_verbatim(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "Terkait memori lain.",
                "body": "## Ringkasan\n\nLihat [[feedback-sample-design-preferences]] dan [[Rencana 2026 #1]].\n",
            }
        )
        path = self.write_memory(LINKED_STEM + ".md", LINKED_TEXT)
        _, content = nm.build_note(path, self.ref_for(path), self.proj)
        self.assertIn("[[feedback-sample-design-preferences]]", content)
        self.assertIn("[[Rencana 2026 #1]]", content)

    def test_the_summarizer_failure_never_falls_back_to_the_raw_body(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = "garbage"
        path = self.write_memory()
        with self.assertRaises(nm.SyncError):
            nm.summarize_note(path, self.ref_for(path), self.proj)
        out = nm.sync_file(path, self.ref_for(path), self.proj)
        self.assertEqual(out.status, "failed")
        self.assertEqual(out.detail, "summarizer returned no usable output")
        log = self.run_worker(path)
        self.assertIn("ERROR sync failed: summarizer returned no usable output -> " + EXPECTED_VAULT, log)
        self.assertEqual(server.state.requests, [])
        self.assertNotIn("Wants clean", log)

    def test_output_that_trips_the_gate_is_blocked_and_nothing_is_rendered(self):
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = LEAK_SECRET_LINE
        path = self.write_memory("infra_notes.md", LEAK_TEXT)
        note = nm.summarize_note(path, self.ref_for(path), self.proj)
        self.assertEqual((note.content, note.category), (None, LEAK_SECRET_CATEGORY))
        self.assertEqual(note.vault_path, INFRA_VAULT)
        self.assertEqual(note.counts, dict.fromkeys(nm.REDACT_KINDS, 0))


# --------------------------------------------------------------------------- the background worker


class WorkerTests(EnvTestCase):
    def test_worker_mirrors_and_logs_only_the_result(self):
        server = self.start_server()
        self.write_token()
        log = self.run_worker(self.write_memory())
        self.assertIn("OK mirrored " + EXPECTED_VAULT, log)
        self.assertEqual(server.state.writes[0]["path"], EXPECTED_VAULT)
        self.assertNotIn("Wants clean", log)
        self.assertNotIn("Ringkasan", log)

    def test_worker_keeps_its_locks_under_the_state_dir(self):
        self.start_server()
        self.write_token()
        self.run_worker(self.write_memory())
        locks = os.path.join(self.state_dir, "locks")
        self.assertEqual(stat.S_IMODE(os.stat(locks).st_mode), 0o700)
        names = sorted(os.listdir(locks))
        self.assertEqual(len([n for n in names if n.startswith("vault-")]), 1)
        self.assertEqual(len([n for n in names if n.endswith(".gen")]), 1)
        for name in names:
            if name.endswith(".lock"):
                mode = stat.S_IMODE(os.stat(os.path.join(locks, name)).st_mode)
                self.assertEqual(mode, 0o600, name)

    def test_worker_without_a_login_spends_no_haiku_call(self):
        self.start_server()
        path = self.write_memory()
        code, out, err = self.run_cli(["worker", path])
        self.assertEqual(code, 1)
        self.assertIn("ERROR sync failed: not logged in to the notes vault", self.sync_log())
        self.assertEqual(self.claude_calls(), [])

    def test_worker_on_something_that_is_not_a_memory_file(self):
        code, out, err = self.run_cli(["worker", os.path.join(self.proj, "README.md")])
        self.assertEqual(code, 2)
        self.assertIn("not a Claude Code memory file", self.sync_log())

    def test_worker_on_a_missing_file(self):
        code, out, err = self.run_cli(["worker", os.path.join(self.mem_dir, "gone.md")])
        self.assertEqual(code, 1)
        self.assertIn("cannot read memory file gone.md", self.sync_log())

    def test_a_crash_is_logged_not_raised(self):
        self.write_token()
        with mock.patch.object(nm, "sync_file", side_effect=RuntimeError("kaboom")):
            code, out, err = self.run_cli(["worker", self.write_memory()])
        self.assertEqual(code, 1)
        self.assertIn("ERROR worker crashed: RuntimeError: kaboom", self.sync_log())


class DebounceTests(EnvTestCase):
    def start_worker(self, path, results, label):
        t = threading.Thread(
            target=lambda: results.__setitem__(label, nm.main(["worker", path, "--cwd", self.proj]))
        )
        t.start()
        return t

    def edit(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def test_two_workers_for_one_file_write_once_with_the_newest_content(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_DEBOUNCE"] = "1.0"
        path = self.write_memory("deb.md", "---\nname: deb\n---\nversion one\n")
        key = nm._lock_key(os.path.realpath(path))
        results = {}
        first = self.start_worker(path, results, "a")
        self.assertTrue(self.wait_for(lambda: nm._read_generation(key) == 1, 10))
        self.edit(path, "---\nname: deb\n---\nversion two\n")
        second = self.start_worker(path, results, "b")
        first.join(30)
        second.join(30)
        self.assertEqual(results, {"a": 0, "b": 0})
        self.assertEqual(len(server.state.writes), 1)
        self.assertIn("Catatan: version two", server.state.writes[0]["content"])
        self.assertEqual(len(self.claude_calls()), 1)
        log = self.sync_log()
        self.assertEqual(log.count("INFO superseded by a newer edit: deb.md"), 1)
        self.assertEqual(log.count("OK mirrored"), 1)

    def test_a_burst_of_edits_is_coalesced_into_one_write(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_DEBOUNCE"] = "1.2"
        path = self.write_memory("burst.md", "---\nname: burst\n---\nversion 0\n")
        key = nm._lock_key(os.path.realpath(path))
        results, threads = {}, []
        for i in range(1, 4):
            self.edit(path, "---\nname: burst\n---\nversion %d\n" % i)
            threads.append(self.start_worker(path, results, i))
            self.assertTrue(self.wait_for(lambda: nm._read_generation(key) == i, 10))
        for t in threads:
            t.join(30)
        self.assertEqual(results, {1: 0, 2: 0, 3: 0})
        self.assertEqual(len(server.state.writes), 1)
        self.assertIn("Catatan: version 3", server.state.writes[0]["content"])
        self.assertEqual(self.sync_log().count("superseded"), 2)

    def test_an_edit_during_a_running_summary_is_written_after_it_in_order(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_DEBOUNCE"] = "0.3"
        os.environ["FAKE_CLAUDE_SLEEP"] = "1.0"
        path = self.write_memory("slow.md", "---\nname: slow\n---\nversion one\n")
        results = {}
        first = self.start_worker(path, results, "a")
        self.assertTrue(self.wait_for(lambda: len(self.claude_calls()) == 0 and nm._read_generation(nm._lock_key(os.path.realpath(path))) == 1, 10))
        time.sleep(0.6)  # the first worker is inside its Haiku call by now
        self.edit(path, "---\nname: slow\n---\nversion two\n")
        second = self.start_worker(path, results, "b")
        first.join(30)
        second.join(30)
        self.assertEqual(results, {"a": 0, "b": 0})
        contents = [w["content"] for w in server.state.writes]
        self.assertEqual(len(contents), 2)
        self.assertIn("version one", contents[0])
        self.assertIn("version two", contents[1])
        calls = self.claude_calls()
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(calls[0]["t1"], calls[1]["t0"])  # never two Haiku calls for one note


# --------------------------------------------------------------------------- the machine-wide worker slots


class WorkerSlotTests(EnvTestCase):
    """At most NOTES_SYNC_MAX_WORKERS hook workers run the summarizer at the same time."""

    def setUp(self):
        EnvTestCase.setUp(self)
        os.environ.pop("NOTES_SYNC_MAX_WORKERS", None)
        os.environ["NOTES_SYNC_SLOT_WAIT"] = "30"  # no worker thread outlives its test
        for name, value in (("SLOT_POLL_SECONDS", 0.1), ("SLOT_POLL_JITTER", 0.05)):
            patcher = mock.patch.object(nm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.held = []
        self.threads = []
        # LIFO: the slots are released first, so a waiting worker can finish; every worker is
        # joined before the environment patch ends, so none can reach the real state dir.
        self.addCleanup(self.join_workers)
        self.addCleanup(self.release_slots)

    def join_workers(self):
        for t in self.threads:
            t.join(60)

    def locks_dir(self):
        d = os.path.join(self.state_dir, "locks")
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def hold_slots(self, count):
        """Take the first `count` slot files the way running workers do."""
        import fcntl

        for i in range(count):
            fd = os.open(
                os.path.join(self.locks_dir(), "slot-%d.lock" % i),
                os.O_CREAT | os.O_RDWR,
                0o600,
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.held.append(fd)

    def release_slots(self):
        while self.held:
            os.close(self.held.pop())

    def slot_is_free(self, i):
        import fcntl

        fd = os.open(
            os.path.join(self.locks_dir(), "slot-%d.lock" % i),
            os.O_CREAT | os.O_RDWR,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)  # closing also drops the lock just taken
        return True

    def start_worker(self, path, results, label):
        t = threading.Thread(
            target=lambda: results.__setitem__(
                label, nm.main(["worker", path, "--cwd", self.proj])
            )
        )
        t.daemon = True
        t.start()
        self.threads.append(t)
        return t

    def write_numbered(self, count):
        return [
            self.write_memory(
                "w%d.md" % i, "---\nname: w%d\n---\nnote number %d\n" % (i, i)
            )
            for i in range(count)
        ]

    def vault_paths(self, count):
        return ["Memory/Claude Code/Notes Skill/w%d.md" % i for i in range(count)]

    def test_five_workers_never_run_more_than_two_summaries_at_once(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_MAX_WORKERS"] = "2"
        os.environ["FAKE_CLAUDE_SLEEP"] = "1.5"
        results = {}
        threads = [
            self.start_worker(p, results, i)
            for i, p in enumerate(self.write_numbered(5))
        ]
        for t in threads:
            t.join(90)
        self.assertEqual(results, dict((i, 0) for i in range(5)))
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes), self.vault_paths(5)
        )
        calls = self.claude_calls()
        self.assertEqual(len(calls), 5)
        self.assertEqual(max_overlap(calls), 2)
        log = self.sync_log()
        self.assertEqual(log.count("OK mirrored"), 5)
        self.assertEqual(log.count("INFO waiting for a worker slot (2 busy): "), 3)
        self.assertNotIn("ERROR", log)
        locks = sorted(n for n in os.listdir(self.locks_dir()) if n.startswith("slot-"))
        self.assertEqual(locks, ["slot-0.lock", "slot-1.lock"])
        self.assertTrue(self.slot_is_free(0) and self.slot_is_free(1))

    def test_one_slot_makes_the_workers_run_one_after_the_other(self):
        server = self.start_server()
        self.write_token()
        os.environ["NOTES_SYNC_MAX_WORKERS"] = "1"
        os.environ["FAKE_CLAUDE_SLEEP"] = "0.5"
        results = {}
        threads = [
            self.start_worker(p, results, i)
            for i, p in enumerate(self.write_numbered(3))
        ]
        for t in threads:
            t.join(60)
        self.assertEqual(results, dict((i, 0) for i in range(3)))
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes), self.vault_paths(3)
        )
        self.assertEqual(max_overlap(self.claude_calls()), 1)

    def test_a_worker_superseded_while_it_waits_exits_without_calling_claude(self):
        server = self.start_server()
        self.write_token()
        self.hold_slots(2)
        path = self.write_memory("deb.md", "---\nname: deb\n---\nversion one\n")
        results = {}
        first = self.start_worker(path, results, "a")
        self.assertTrue(
            self.wait_for(
                lambda: "INFO waiting for a worker slot (2 busy): deb.md"
                in self.sync_log(),
                10,
            )
        )
        with open(path, "w") as f:
            f.write("---\nname: deb\n---\nversion two\n")
        second = self.start_worker(path, results, "b")
        first.join(10)
        self.assertFalse(first.is_alive())
        self.assertEqual(results, {"a": 0})
        self.assertIn("INFO superseded by a newer edit: deb.md", self.sync_log())
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.writes, [])
        self.assertTrue(second.is_alive())  # the newest one still waits for a slot
        self.release_slots()
        second.join(30)
        self.assertEqual(results, {"a": 0, "b": 0})
        self.assertEqual(len(server.state.writes), 1)
        self.assertIn("Catatan: version two", server.state.writes[0]["content"])
        self.assertEqual(len(self.claude_calls()), 1)
        self.assertEqual(self.sync_log().count("OK mirrored"), 1)

    def test_a_worker_superseded_just_after_it_got_a_slot_releases_it(self):
        server = self.start_server()
        self.write_token()
        path = self.write_memory("late.md", "---\nname: late\n---\nversion one\n")
        key = nm._lock_key(os.path.realpath(path))
        try_slot = nm._try_slot

        def try_then_edit(limit):
            slot, busy = try_slot(limit)
            nm._bump_generation(key)  # a newer edit's worker starts at this moment
            return slot, busy

        # Another worker holds the lock of this vault path. A superseded worker must leave at
        # once instead of queueing for that lock while it holds a slot.
        vault_lock = os.path.join(
            self.locks_dir(),
            "vault-%s.lock" % nm._lock_key("Memory/Claude Code/Notes Skill/late.md"),
        )
        results = {}
        with nm._FileLock(vault_lock), mock.patch.object(
            nm, "_try_slot", try_then_edit
        ):
            worker = self.start_worker(path, results, "w")
            worker.join(10)
            self.assertFalse(worker.is_alive())
        self.assertEqual(results, {"w": 0})
        self.assertIn("INFO superseded by a newer edit: late.md", self.sync_log())
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.writes, [])
        self.assertTrue(self.slot_is_free(0))

    def test_a_worker_that_finds_no_slot_in_time_gives_up_without_a_write(self):
        server = self.start_server()
        self.write_token()
        self.hold_slots(2)
        os.environ["NOTES_SYNC_SLOT_WAIT"] = "0.5"
        path = self.write_memory()
        started = time.monotonic()
        code, out, err = self.run_cli(["worker", path, "--cwd", self.proj])
        elapsed = time.monotonic() - started
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertLess(elapsed, 10)
        log = self.sync_log()
        rel = "sample-design-preferences.md"
        self.assertEqual(
            log.count("INFO waiting for a worker slot (2 busy): " + rel), 1
        )
        self.assertEqual(log.count("WARN slot wait timed out: " + rel), 1)
        self.assertNotIn("mirrored", log)
        self.assertNotIn("ERROR", log)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.writes, [])
        self.assertEqual(server.state.requests, [])

    def test_the_detached_worker_exits_zero_at_once_when_slot_wait_is_zero(self):
        server = self.start_server()
        self.write_token()
        self.hold_slots(2)  # held by this process; the worker below is another one
        os.environ["NOTES_SYNC_SLOT_WAIT"] = "0"
        proc = subprocess.run(
            [sys.executable, SCRIPT, "worker", self.write_memory(), "--cwd", self.proj],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=60,
        )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertIn(
            "WARN slot wait timed out: sample-design-preferences.md", self.sync_log()
        )
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.writes, [])

    def test_a_killed_process_leaves_no_stale_slot(self):
        self.start_server()
        self.write_token()
        holder_code = (
            "import fcntl, os, sys, time\n"
            "for i in range(2):\n"
            "    fd = os.open(os.path.join(sys.argv[1], 'slot-%d.lock' % i),\n"
            "                 os.O_CREAT | os.O_RDWR, 0o600)\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('held', flush=True)\n"
            "time.sleep(120)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, self.locks_dir()],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertFalse(self.slot_is_free(0) or self.slot_is_free(1))
        holder.kill()
        holder.wait(30)
        log = self.run_worker(self.write_memory())
        self.assertIn("OK mirrored " + EXPECTED_VAULT, log)
        self.assertNotIn("waiting for a worker slot", log)

    def test_the_limit_is_two_when_the_setting_is_missing_or_invalid(self):
        os.environ.pop("NOTES_SYNC_MAX_WORKERS", None)
        self.assertEqual(nm.DEFAULT_MAX_WORKERS, 2)
        self.assertEqual(nm.max_workers(), 2)
        for value in ("abc", "", " ", "2.5", "1e3", "nan", "two"):
            os.environ["NOTES_SYNC_MAX_WORKERS"] = value
            self.assertEqual(nm.max_workers(), 2, repr(value))
        for value, want in (("1", 1), ("3", 3), (" 4 ", 4), ("0", 1), ("-5", 1)):
            os.environ["NOTES_SYNC_MAX_WORKERS"] = value
            self.assertEqual(nm.max_workers(), want, repr(value))

    def test_the_wait_is_an_hour_when_the_setting_is_missing_or_invalid(self):
        os.environ.pop("NOTES_SYNC_SLOT_WAIT", None)
        self.assertEqual(nm.slot_wait_seconds(), 3600.0)
        for value in ("abc", "", " ", "nan", "an hour"):
            os.environ["NOTES_SYNC_SLOT_WAIT"] = value
            self.assertEqual(nm.slot_wait_seconds(), 3600.0, repr(value))
        for value, want in (("90", 90.0), ("0.5", 0.5), ("0", 0.0), ("-1", 0.0)):
            os.environ["NOTES_SYNC_SLOT_WAIT"] = value
            self.assertEqual(nm.slot_wait_seconds(), want, repr(value))

    def test_an_invalid_limit_acts_as_two_slots_and_a_larger_one_opens_a_third(self):
        server = self.start_server()
        self.write_token()
        self.hold_slots(2)
        os.environ["NOTES_SYNC_SLOT_WAIT"] = "0"
        os.environ["NOTES_SYNC_MAX_WORKERS"] = "many"
        log = self.run_worker(self.write_memory())
        self.assertIn("INFO waiting for a worker slot (2 busy): ", log)
        self.assertIn("WARN slot wait timed out: ", log)
        self.assertEqual(server.state.writes, [])
        os.environ["NOTES_SYNC_MAX_WORKERS"] = "3"
        log = self.run_worker(self.write_memory())
        self.assertIn("OK mirrored " + EXPECTED_VAULT, log)
        self.assertEqual(len(server.state.writes), 1)

    def test_push_and_sync_all_do_not_use_the_worker_slots(self):
        server = self.start_server()
        self.write_token()
        self.hold_slots(2)
        os.environ["NOTES_SYNC_SLOT_WAIT"] = "0"
        path = self.write_memory()
        code, out, err = self.run_cli(["push", path])
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli(["sync-all", "--jobs", "1"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(server.state.writes), 2)
        self.assertNotIn("worker slot", self.sync_log())


# --------------------------------------------------------------------------- sync-all with parallel jobs


def max_overlap(calls):
    return max(
        sum(1 for o in calls if o["t0"] < c["t1"] and o["t1"] > c["t0"]) for c in calls
    )


class SyncAllJobsTests(EnvTestCase):
    def populate(self, count=4):
        for i in range(count):
            self.write_memory(
                "m%d.md" % i, "---\nname: m%d\n---\nnote number %d\n" % (i, i)
            )

    def test_jobs_2_writes_every_file_with_two_calls_at_a_time(self):
        server = self.start_server()
        self.write_token()
        self.populate(4)
        os.environ["FAKE_CLAUDE_SLEEP"] = "0.6"
        code, out, err = self.run_cli(["sync-all", "--jobs", "2"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            sorted(w["path"] for w in server.state.writes),
            ["Memory/Claude Code/Notes Skill/m%d.md" % i for i in range(4)],
        )
        self.assertIn("4 mirrored, 0 failed, 0 skipped, 0 blocked", out)
        calls = self.claude_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(max_overlap(calls), 2)

    def test_jobs_1_is_sequential(self):
        self.start_server()
        self.write_token()
        self.populate(3)
        os.environ["FAKE_CLAUDE_SLEEP"] = "0.3"
        code, out, err = self.run_cli(["sync-all", "--jobs", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(max_overlap(self.claude_calls()), 1)

    def test_default_is_three_jobs(self):
        self.assertEqual(nm.DEFAULT_JOBS, 3)
        self.start_server()
        self.write_token()
        self.populate(6)
        os.environ["FAKE_CLAUDE_SLEEP"] = "0.6"
        code, out, err = self.run_cli(["sync-all"])
        self.assertEqual(code, 0)
        self.assertEqual(max_overlap(self.claude_calls()), 3)

    def test_limit_caps_the_number_of_files(self):
        server = self.start_server()
        self.write_token()
        self.populate(4)
        code, out, err = self.run_cli(["sync-all", "--limit", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(len(server.state.writes), 2)
        self.assertEqual(len(self.claude_calls()), 2)
        self.assertIn("2 mirrored, 0 failed, 0 skipped, 0 blocked", out)

    def test_dry_run_makes_no_haiku_call_and_no_network_call(self):
        self.populate(3)
        with mock.patch.object(nm, "http_request", side_effect=AssertionError("network used")):
            code, out, err = self.run_cli(["sync-all", "--dry-run", "--jobs", "2", "--limit", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("plan: "), 2)
        self.assertIn("2 planned, 0 failed, 0 skipped, 0 blocked", out)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(os.path.exists(self.state_dir))

    def test_a_failed_summary_is_counted_and_the_run_goes_on(self):
        server = self.start_server()
        self.write_token()
        self.populate(3)
        seq = os.path.join(self.tmp, "seq.json")
        with open(seq, "w") as f:
            json.dump(["garbage", "garbage"], f)  # both attempts for the first file
        os.environ["FAKE_CLAUDE_SEQ"] = seq
        code, out, err = self.run_cli(["sync-all", "--jobs", "1"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL Memory/Claude Code/Notes Skill/m0.md: summarizer returned no usable output", out)
        self.assertIn("2 mirrored, 1 failed, 0 skipped, 0 blocked", out)
        self.assertEqual(len(server.state.writes), 2)

    def test_not_logged_in_stops_before_any_haiku_call(self):
        server = self.start_server()
        self.populate(3)
        code, out, err = self.run_cli(["sync-all"])
        self.assertEqual(code, 1)
        self.assertIn("not logged in", out)
        self.assertIn("stopping", out)
        self.assertEqual(out.count("FAIL"), 1)
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(server.state.requests, [])

    def test_an_authentication_error_mid_run_stops_submitting(self):
        server = self.start_server()
        server.state.expected_refresh = "something-else"  # the refresh will be refused
        self.write_token(access="at-stale")
        self.populate(4)
        code, out, err = self.run_cli(["sync-all", "--jobs", "1"])
        self.assertEqual(code, 1)
        self.assertEqual(out.count("FAIL"), 1)
        self.assertIn("stopping: authentication problem", out)
        self.assertEqual(len(self.claude_calls()), 1)
        self.assertIn("0 mirrored, 1 failed", out)


# --------------------------------------------------------------------------- summarize --print and push


class SummarizeCommandTests(EnvTestCase):
    def test_print_shows_the_note_and_writes_nothing(self):
        path = self.write_memory()
        with mock.patch.object(nm, "http_request", side_effect=AssertionError("network used")):
            code, out, err = self.run_cli(["summarize", path, "--print"])
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            expected_note(
                "Ringkasan Wants clean and compact UI.",
                "## Ringkasan\n\nCatatan: Wants clean and compact UI.\n",
                written=False,
            ),
        )
        self.assertEqual(
            err,
            "model: haiku; source gate: clean; redaction of the summary: nothing replaced\n",
        )
        self.assertEqual(len(self.claude_calls()), 1)
        # The summarizer runs in the state dir, so it exists; nothing else is written to it.
        self.assertEqual(os.listdir(self.state_dir), [])

    def test_print_reports_what_the_redaction_changed(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {"summary": "Hubungi ops@example.com.", "body": "## Ringkasan\n\nServer 10.0.0.5 aktif.\n"}
        )
        code, out, err = self.run_cli(["summarize", self.write_memory(), "--print"])
        self.assertEqual(code, 0)
        self.assertIn("Server [ip] aktif.", out)
        self.assertIn(
            "redaction of the summary: ip=1 email=1 domain=0 path=0 id=0 account=0", err
        )

    def test_print_reports_a_flagged_source(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = CLEAN_OUTPUT
        path = self.write_memory("infra_notes.md", SECRET_TEXT)
        code, out, err = self.run_cli(["summarize", path, "--print"])
        self.assertEqual(code, 0)
        self.assertIn("source gate: flagged (credential URL)", err)
        self.assertNotIn(FAKE_PW, out + err)

    def test_a_blocked_note_prints_only_its_category(self):
        os.environ["FAKE_CLAUDE_LEAK_LINE"] = LEAK_SECRET_LINE
        path = self.write_memory("infra_notes.md", LEAK_TEXT)
        code, out, err = self.run_cli(["summarize", path, "--print"])
        self.assertEqual(code, 3)
        self.assertEqual((out, err), ("blocked (%s)\n" % LEAK_SECRET_CATEGORY, ""))

    def test_the_summarizer_failing_exits_1(self):
        os.environ["FAKE_CLAUDE_OUTPUT"] = "garbage"
        code, out, err = self.run_cli(["summarize", self.write_memory(), "--print"])
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "summarize failed: summarizer returned no usable output\n")

    def test_the_print_flag_is_required_and_the_file_must_be_a_memory_file(self):
        self.assertEqual(self.run_cli(["summarize", self.write_memory()])[0], 2)
        code, out, err = self.run_cli(["summarize", os.path.join(self.proj, "README.md"), "--print"])
        self.assertEqual(code, 2)
        self.assertIn("not a Claude Code memory file", err)
        self.assertEqual(self.claude_calls(), [])


class PushSummaryTests(EnvTestCase):
    def test_push_with_no_login_fails_before_haiku(self):
        self.start_server()
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 1)
        self.assertIn("push failed: not logged in", err)
        self.assertEqual(self.claude_calls(), [])

    def test_a_summarizer_failure_exits_1_and_writes_nothing(self):
        server = self.start_server()
        self.write_token()
        os.environ["FAKE_CLAUDE_OUTPUT"] = "garbage"
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 1)
        self.assertEqual(err, "push failed: summarizer returned no usable output\n")
        self.assertEqual(server.state.requests, [])

    def test_push_writes_the_summary_not_the_raw_file(self):
        server = self.start_server()
        self.write_token()
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 0, err)
        self.assertEqual(server.state.writes[0]["content"].count("Wants clean and compact UI"), 2)
        self.assertNotIn("metadata:", server.state.writes[0]["content"])
        self.assertNotIn("originSessionId", server.state.writes[0]["content"])



# --------------------------------------------------------------------------- account redaction

TERMS_ENV = "NOTES_SYNC_REDACT_TERMS"
ACCOUNT_NOTE = (
    "---\n"
    "name: handle-note\n"
    "description: owner my-github-handle\n"
    "---\n"
    "Clone my-github-handle/notes-skill and ping second-account.\n"
)


class AccountRedactionTests(EnvTestCase):
    def set_terms_file(self, text):
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, "redact-terms.txt"), "w", encoding="utf-8") as f:
            f.write(text)

    def red(self, text):
        return nm.redact_text(text)[0]

    def test_account_is_a_redaction_kind_and_counts_carry_it(self):
        self.assertEqual(nm.REDACT_KINDS[-1], "account")
        os.environ[TERMS_ENV] = "alice"
        out, counts = nm.redact_text("alice 10.0.0.5 alice/notes-skill")
        self.assertEqual(out, "[akun] [ip] [akun]/notes-skill")
        self.assertEqual(counts, dict(dict.fromkeys(nm.REDACT_KINDS, 0), ip=1, account=2))
        self.assertTrue(nm._fmt_counts(counts).endswith("id=0 account=2"))

    def test_local_username_from_the_home_directory_and_the_login_name(self):
        os.environ["HOME"] = os.path.join(self.tmp, "Users", "zoltan-dev")
        with mock.patch("getpass.getuser", return_value="zoltanlogin"):
            out, counts = nm.redact_text("Owner Zoltan-Dev, login ZOLTANLOGIN, zoltan-dev.")
        self.assertEqual(out, "Owner [akun], login [akun], [akun].")
        self.assertEqual(counts["account"], 3)

    def test_generic_and_short_local_names_are_not_terms(self):
        for home_name, login in (("admin", "user"), ("root", "ubuntu"), ("ab", "xy"), ("home", "guest")):
            with self.subTest(home=home_name, login=login):
                os.environ["HOME"] = os.path.join(self.tmp, "h", home_name)
                with mock.patch("getpass.getuser", return_value=login):
                    self.assertEqual(nm.account_terms(), [])
                    text = "admin user ubuntu root home guest ab xy"
                    self.assertEqual(self.red(text), text)

    def test_a_login_name_that_cannot_be_read_is_ignored(self):
        os.environ["HOME"] = os.path.join(self.tmp, "Users", "zoltan-dev")
        with mock.patch("getpass.getuser", side_effect=KeyError("no user")):
            self.assertEqual(nm.account_terms(), ["zoltan-dev"])

    def test_terms_from_the_environment(self):
        os.environ[TERMS_ENV] = " my-github-handle , second-account,, "
        self.assertEqual(
            self.red("my-github-handle pushed; second-account reviewed"),
            "[akun] pushed; [akun] reviewed",
        )

    def test_terms_from_the_file_skip_blank_lines_and_comments(self):
        self.set_terms_file(
            "# accounts\n\nmy-github-handle\r\n  # indented comment\n  second-account  \n\n"
        )
        self.assertEqual(nm.account_terms(), ["my-github-handle", "second-account"])
        self.assertEqual(
            self.red("my-github-handle, second-account and # accounts"),
            "[akun], [akun] and # accounts",
        )

    def test_no_terms_file_means_no_file_terms(self):
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "redact-terms.txt")))
        self.assertEqual(nm.account_terms(), [])
        self.assertEqual(self.red("alice"), "alice")

    def test_terms_are_merged_deduplicated_case_insensitively_and_longest_first(self):
        os.environ[TERMS_ENV] = "Alice,alice,abc"
        self.set_terms_file("ALICE\nabcdef\n")
        self.assertEqual([t.lower() for t in nm.account_terms()], ["abcdef", "alice", "abc"])

    def test_matching_is_case_insensitive(self):
        os.environ[TERMS_ENV] = "Alice"
        self.assertEqual(self.red("ALICE alice Alice aLiCe"), "[akun] [akun] [akun] [akun]")

    def test_only_whole_tokens_match(self):
        os.environ[TERMS_ENV] = "alice"
        untouched = (
            "malice",
            "alice_bot",
            "bot_alice",
            "alice-bot",
            "bot-alice",
            "alice2",
            "1alice",
            "alice.md",
            "alice.example",
            "pre.alice",
        )
        for text in untouched:
            with self.subTest(text=text):
                self.assertEqual(self.red(text), text)
        replaced = (
            ("alice", "[akun]"),
            ("(alice)", "([akun])"),
            ("by alice, bob", "by [akun], bob"),
            ("alice's repo", "[akun]'s repo"),
            ("@alice", "@[akun]"),
            ("`alice`", "`[akun]`"),
            ("alice: yes", "[akun]: yes"),
            ("ends with alice.", "ends with [akun]."),
            ("alice.\nnext", "[akun].\nnext"),
            ("alice...", "[akun]..."),
        )
        for text, want in replaced:
            with self.subTest(text=text):
                self.assertEqual(self.red(text), want)

    def test_the_longest_term_wins(self):
        os.environ[TERMS_ENV] = "alice,alice-bot"
        out, counts = nm.redact_text("alice-bot and alice")
        self.assertEqual((out, counts["account"]), ("[akun] and [akun]", 2))
        os.environ[TERMS_ENV] = "alice"
        self.assertEqual(self.red("alice-bot and alice"), "alice-bot and [akun]")

    def test_github_owner_repo_keeps_only_the_repo(self):
        os.environ[TERMS_ENV] = "alice"
        self.assertEqual(self.red("git clone alice/notes-skill"), "git clone [akun]/notes-skill")
        self.assertEqual(self.red("fork of notes-skill/alice"), "fork of notes-skill/[akun]")
        self.assertEqual(
            self.red("git@github.com:alice/notes-skill.git"), "[email]:[akun]/notes-skill.git"
        )
        self.assertEqual(self.red("https://github.com/alice/notes-skill"), "[url]")
        self.assertEqual(self.red("github.com/alice/notes-skill"), "[domain]")

    def test_wikilinks_are_left_alone(self):
        os.environ[TERMS_ENV] = "alice"
        self.assertEqual(
            self.red("[[alice]] and alice and [[notes by alice]]"),
            "[[alice]] and [akun] and [[notes by alice]]",
        )

    def test_placeholders_of_the_other_stages_are_not_split(self):
        os.environ[TERMS_ENV] = "id,url,akun"
        out = self.red("uuid 550e8400-e29b-41d4-a716-446655440000 at https://x.example.com/a or id, url")
        self.assertEqual(out, "uuid [id] at [url] or [akun], [akun]")

    def test_account_redaction_is_idempotent(self):
        os.environ[TERMS_ENV] = "alice,my-github-handle"
        once = self.red("alice/notes-skill by my-github-handle (alice). 10.0.0.5")
        self.assertEqual(once, "[akun]/notes-skill by [akun] ([akun]). [ip]")
        self.assertEqual(nm.redact_text(once), (once, dict.fromkeys(nm.REDACT_KINDS, 0)))

    def test_frontmatter_keys_are_never_touched(self):
        os.environ[TERMS_ENV] = "type,project,source,summary,memory,updated,tags,name"
        text = "---\nname: n\ndescription: type of project summary\nmetadata:\n  type: reference\n---\nbody\n"
        out = nm.convert_memory(text, "n", "Notes Skill", "2026-12-04")
        meta, body = nm.parse_frontmatter(out)
        self.assertEqual(
            list(meta),
            ["type", "project", "category", "memory_type", "source", "redacted", "tags", "summary", "updated"],
        )
        self.assertEqual((meta["type"], meta["source"]), ("memory", "claude-code"))
        self.assertEqual(meta["summary"], "[akun] of [akun] [akun]")

    def test_a_memory_named_after_an_account_cannot_leak_through_its_name(self):
        os.environ[TERMS_ENV] = "alice"
        text = "---\nname: alice\ndescription: about alice\n---\nbody about alice\n"
        path = self.write_memory("owner-file.md", text)
        ref = nm.classify_memory_path(path)
        vault_path, content = nm.build_note(path, ref, self.proj)
        self.assertEqual(vault_path, "Memory/Claude Code/Notes Skill/akun.md")
        self.assertNotIn("alice", vault_path.lower() + content.lower())
        self.assertEqual(nm.quick_vault_path(path, ref, self.proj), vault_path)
        regex_only = nm.analyze_note(path, ref, self.proj)
        self.assertEqual(regex_only.vault_path, vault_path)
        self.assertNotIn("alice", regex_only.content)
        self.assertTrue(regex_only.counts["account"] >= 3)

    def test_a_name_and_a_stem_that_hold_owner_slash_repo(self):
        os.environ[TERMS_ENV] = "alice"
        path = self.write_memory("a.md", "---\nname: alice/notes-skill\n---\nbody\n")
        ref = nm.classify_memory_path(path)
        note = nm.analyze_note(path, ref, self.proj)
        self.assertEqual(note.vault_path, "Memory/Claude Code/Notes Skill/akun notes-skill.md")
        self.assertIn("# [akun]/notes-skill\n", note.content)
        path = self.write_memory("alice.md", "no frontmatter alice\n")
        note = nm.analyze_note(path, nm.classify_memory_path(path), self.proj)
        self.assertNotIn("alice", note.vault_path + note.content)

    def test_an_account_in_a_subfolder_name_is_redacted(self):
        os.environ[TERMS_ENV] = "alice"
        path = self.write_memory("n.md", CLEAN_TEXT, sub="alice")
        note = nm.analyze_note(path, nm.classify_memory_path(path), self.proj)
        self.assertEqual(note.vault_path, "Memory/Claude Code/Notes Skill/akun/clean-note.md")
        self.assertEqual(note.counts["account"], 1)

    def test_the_project_name_from_the_cwd_is_redacted(self):
        os.environ[TERMS_ENV] = "alice,my-github-handle"
        self.assertEqual(nm.derive_project("/Users/x/alice", None), "akun")
        for dirname, want in (("alice", "akun"), ("my-github-handle", "akun"), ("alice-site", "akun Site")):
            with self.subTest(dirname=dirname):
                proj = os.path.join(self.home, "work", dirname)
                mem = os.path.join(self.cfg, "projects", nm._slugify(proj), "memory")
                os.makedirs(mem)
                path = os.path.join(mem, "n.md")
                with open(path, "w") as f:
                    f.write(CLEAN_TEXT)
                note = nm.analyze_note(path, nm.classify_memory_path(path), proj)
                self.assertEqual(note.vault_path, "Memory/Claude Code/%s/clean-note.md" % want)
                self.assertEqual(nm.parse_frontmatter(note.content)[0]["project"], want)
                self.assertEqual(note.counts["account"], 1)

    def test_the_hook_worker_and_log_never_carry_the_account(self):
        server = self.start_server()
        self.write_token()
        os.environ[TERMS_ENV] = "alice"
        text = "---\nname: alice\ndescription: about alice\n---\nbody about alice\n"
        path = self.write_memory("owner-file.md", text)
        out, popen, log = self.hook_then_worker(self.hook_payload(path))
        self.assertNotIn("alice", out + log)
        self.assertEqual(len(server.state.writes), 1)
        write = server.state.writes[0]
        self.assertEqual(write["path"], "Memory/Claude Code/Notes Skill/akun.md")
        self.assertNotIn("alice", write["content"])

    def test_a_handle_in_the_haiku_output_is_redacted_before_the_vault_write(self):
        server = self.start_server()
        self.write_token()
        os.environ[TERMS_ENV] = "my-github-handle"
        self.set_terms_file("second-account\n")
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "Repo milik my-github-handle.",
                "body": "## Ringkasan\n\nClone `my-github-handle/notes-skill`, review oleh Second-Account.\n",
            }
        )
        code, out, err = self.run_cli(["push", self.write_memory()])
        self.assertEqual(code, 0, err)
        content = server.state.writes[0]["content"]
        self.assertIn('summary: "Repo milik [akun]."', content)
        self.assertIn("Clone `[akun]/notes-skill`, review oleh [akun].", content)
        sent = json.dumps(server.state.requests).lower()
        for term in ("my-github-handle", "second-account"):
            self.assertNotIn(term, sent)

    def test_summarize_print_reports_the_account_count(self):
        os.environ[TERMS_ENV] = "my-github-handle"
        os.environ["FAKE_CLAUDE_OUTPUT"] = json.dumps(
            {
                "summary": "Hubungi my-github-handle.",
                "body": "## Ringkasan\n\nServer 10.0.0.5 milik my-github-handle.\n",
            }
        )
        code, out, err = self.run_cli(["summarize", self.write_memory(), "--print"])
        self.assertEqual(code, 0)
        self.assertIn("Server [ip] milik [akun].", out)
        self.assertIn(
            "redaction of the summary: ip=1 email=0 domain=0 path=0 id=0 account=2", err
        )

    def test_scan_counts_accounts_in_the_raw_source_and_totals(self):
        os.environ[TERMS_ENV] = "my-github-handle"
        self.set_terms_file("second-account\n")
        self.write_memory("handle_note.md", ACCOUNT_NOTE)
        self.write_memory("clean_note.md", CLEAN_TEXT)
        code, out, err = self.run_cli(["scan"])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn(
            "redacted (3 replacements: ip=0 email=0 domain=0 path=0 id=0 account=3): "
            "Memory/Claude Code/Notes Skill/handle-note.md",
            lines,
        )
        self.assertIn("replacements: ip=0 email=0 domain=0 path=0 id=0 account=3", lines)
        self.assertNotIn("my-github-handle", out)
        self.assertNotIn("second-account", out)

    def test_scan_reports_account_zero_without_terms(self):
        self.write_memory("clean_note.md", CLEAN_TEXT)
        code, out, err = self.run_cli(["scan"])
        self.assertIn("replacements: ip=0 email=0 domain=0 path=0 id=0 account=0", out.splitlines())

    def test_an_unreadable_terms_file_fails_closed(self):
        os.makedirs(os.path.join(self.state_dir, "redact-terms.txt"))  # exists, cannot be read
        server = self.start_server()
        self.write_token()
        path = self.write_memory(text=ACCOUNT_NOTE)
        code, out, err = self.run_cli(["scan"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL ", out)
        code, out, err = self.run_cli(["push", path])
        self.assertEqual(code, 1)
        self.assertIn("cannot read memory file", err)
        self.assertEqual((server.state.writes, self.claude_calls()), ([], []))
        code, out = self.run_hook(self.hook_payload(path))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.popen.call_count, 0)
        self.assertIn("cannot read memory file", self.sync_log())


if __name__ == "__main__":
    unittest.main()
