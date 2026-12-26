"""Unit tests for dashboard/serve.py."""
import json
import runpy
from pathlib import Path, PurePosixPath

import pytest

import serve
from test_serve_http import request as get


# The JSON files the dashboard fetches (dashboard/js/), stated independently of
# serve.ALLOWED_JSON_SYMLINKS.
REQUIRED_JSON = frozenset({
    "results.json",
    "history.json",
    "health.json",
    "health_history.json",
    "announcement-state.json",
    "run_state.json",
    "dashboard_config.json",
})


# ---------------------------------------------------------------------------
# Path traversal
# ---------------------------------------------------------------------------

class TestPathTraversal:
    @pytest.mark.parametrize(
        "path",
        ["/../secret.txt", "/../../etc/passwd", "/%2e%2e/etc/passwd", "/themes/../etc/passwd"],
    )
    def test_dotdot_paths_are_blocked(self, server, path):
        base, dashboard_dir, _ = server
        secret = dashboard_dir.parent / "secret.txt"
        secret.write_text("TOP SECRET")
        code, _, _ = get(base, path)
        assert code == 403


# ---------------------------------------------------------------------------
# Allowlist enforcement
# ---------------------------------------------------------------------------

class TestAllowlist:
    @pytest.mark.parametrize(
        ("request_path", "filename"),
        [
            ("/", "index.html"),
            ("/index.html", "index.html"),
            ("/style.css", "style.css"),
            ("/cards.css", "cards.css"),
            ("/overlays.css", "overlays.css"),
            ("/report.js", "report.js"),
            ("/report.css", "report.css"),
            ("/vendor/chart.umd.min.js", "vendor/chart.umd.min.js"),
            ("/vendor/inter-variable.woff2", "vendor/inter-variable.woff2"),
        ],
    )
    def test_allowed_static_files_are_served(self, server, request_path, filename):
        base, dashboard_dir, _ = server
        (dashboard_dir / "vendor").mkdir()
        (dashboard_dir / filename).write_text(f"body of {filename}")
        code, _, body = get(base, request_path)
        assert code == 200
        assert body == f"body of {filename}".encode()

    def test_query_string_is_ignored_by_the_allowlist(self, server):
        """Reports load report.css/report.js with a ?v= cache-buster."""
        base, dashboard_dir, _ = server
        (dashboard_dir / "report.js").write_text("// report")
        code, _, body = get(base, "/report.js?v=20261026a")
        assert code == 200
        assert body == b"// report"

    def test_server_source_is_not_served(self, server):
        """Not even when serve.py exists in SERVE_ROOT, as it does in the image.
        (Other unlisted and missing files: test_serve_http.py TestUniform404.)"""
        base, dashboard_dir, _ = server
        (dashboard_dir / "serve.py").write_text("not public")
        code, _, _ = get(base, "/serve.py")
        assert code == 404

    def test_all_json_symlinks_served_as_revalidated_json(self, server):
        """Every allowlisted JSON symlink is served as JSON with no-cache (the
        data changes every run/check). The loop covers whatever production
        allowlists; REQUIRED_JSON pins, independently of it, the files the
        dashboard needs, so dropping one from the allowlist fails here."""
        base, dashboard_dir, results_dir = server
        assert REQUIRED_JSON <= serve.ALLOWED_JSON_SYMLINKS
        for name in sorted(serve.ALLOWED_JSON_SYMLINKS):
            payload = json.dumps({"name": name})
            (results_dir / name).write_text(payload)
            (dashboard_dir / name).symlink_to(results_dir / name)
            code, headers, body = get(base, f"/{name}")
            assert code == 200, f"{name} should be served"
            assert body == payload.encode(), name
            assert headers["cache-control"] == "no-cache", name
            assert headers["content-type"].startswith("application/json"), name

    @pytest.mark.parametrize("name", ["run_state.json", "announcement-state.json"])
    def test_dangling_state_symlink_returns_404(self, server, name):
        """Both symlinks are created unconditionally at container start; the
        targets appear later (run_state.json is seeded by init_state.sh and
        rewritten by run_tests.sh, announcement-state.json after the first
        post). A dangling symlink must 404, not 5xx."""
        base, dashboard_dir, results_dir = server
        (dashboard_dir / name).symlink_to(results_dir / name)
        code, _, _ = get(base, f"/{name}")
        assert code == 404

    def test_arbitrary_results_json_not_widened_by_allowlist(self, server):
        """Only the named JSON files are served, not every *.json in /results/."""
        base, dashboard_dir, results_dir = server
        (results_dir / "secrets.json").write_text('{"token": "leak"}')
        (dashboard_dir / "secrets.json").symlink_to(results_dir / "secrets.json")
        code, _, _ = get(base, "/secrets.json")
        assert code == 404

    def test_symlink_pointing_outside_results_is_blocked(self, server):
        """Symlink to a file outside both SERVE_ROOT and RESULTS_ROOT is denied."""
        base, dashboard_dir, results_dir = server
        outside = dashboard_dir.parent / "outside.json"
        outside.write_text('{"secret": true}')
        (dashboard_dir / "results.json").symlink_to(outside)
        code, _, _ = get(base, "/results.json")
        assert code == 404


# ---------------------------------------------------------------------------
# Theme asset allowlist
# ---------------------------------------------------------------------------

class TestThemeAllowlist:
    @pytest.mark.parametrize(
        ("name", "content", "mime_type"),
        [
            ("tokens.css", ":root { --color-brand-primary: #6366f1; }", "text/css"),
            ("logo.svg", "<svg></svg>", "image/svg+xml"),
        ],
    )
    def test_default_theme_files_served_with_their_mime_type(self, server, name, content, mime_type):
        base, dashboard_dir, _ = server
        theme_dir = dashboard_dir / "themes" / "default"
        theme_dir.mkdir(parents=True)
        (theme_dir / name).write_text(content)

        code, headers, body = get(base, f"/themes/default/{name}")

        assert code == 200
        assert headers["content-type"].startswith(mime_type)
        assert body == content.encode()

    def test_missing_custom_theme_file_returns_404(self, server):
        base, dashboard_dir, results_dir = server
        branding_dir = results_dir / "branding"
        branding_dir.mkdir()
        themes_dir = dashboard_dir / "themes"
        themes_dir.mkdir()
        (themes_dir / "custom").symlink_to(branding_dir)

        code, _, _ = get(base, "/themes/custom/tokens.css")

        assert code == 404

    @pytest.mark.parametrize(
        "path",
        [
            "/themes/default/secret.txt",
            "/themes/default/manifest.webmanifest",
        ],
    )
    def test_disallowed_theme_extensions_are_blocked(self, server, path):
        base, dashboard_dir, _ = server
        target = dashboard_dir.joinpath(*PurePosixPath(path.lstrip("/")).parts)
        target.parent.mkdir(parents=True)
        target.write_text("secret")

        code, _, _ = get(base, path)

        assert code == 404

    def test_custom_theme_symlink_outside_branding_is_blocked(self, server):
        base, dashboard_dir, results_dir = server
        (results_dir / "tokens.css").write_text(":root {}")
        themes_dir = dashboard_dir / "themes" / "custom"
        themes_dir.mkdir(parents=True)
        (themes_dir / "tokens.css").symlink_to(results_dir / "tokens.css")

        code, _, _ = get(base, "/themes/custom/tokens.css")

        assert code == 404

    def test_custom_theme_symlink_inside_branding_uses_requested_suffix(self, server):
        base, dashboard_dir, results_dir = server
        branding_dir = results_dir / "branding"
        branding_dir.mkdir()
        (branding_dir / "actual.txt").write_text(":root {}")
        themes_dir = dashboard_dir / "themes"
        themes_dir.mkdir()
        (themes_dir / "custom").symlink_to(branding_dir)
        (branding_dir / "foo.css").symlink_to(branding_dir / "actual.txt")

        code, headers, body = get(base, "/themes/custom/foo.css")

        assert code == 200
        # MIME type must follow the requested suffix, not the symlink target
        # (otherwise the browser, given X-Content-Type-Options: nosniff, drops
        # the stylesheet because it arrives as text/plain).
        assert headers["content-type"].startswith("text/css")
        assert b":root" in body


# ---------------------------------------------------------------------------
# Served Rally HTML reports (runs/<timestamp>/<service>.html)
# ---------------------------------------------------------------------------

class TestRunReports:
    """The fourth allowlist branch serves the self-contained themed reports under
    /results/<TIMESTAMP>/<service>.html via the /dashboard/runs -> /results
    symlink, gated by RUN_REPORT_RE + RESULTS_ROOT containment. The reports load
    only same-origin assets, so they share the one strict CSP."""

    VALID_TS = "20260612T120000Z"

    def test_valid_report_is_served_with_the_dashboard_csp(self, server):
        """Reports get the same strict policy as index.html (whose directives
        TestSecurityHeaders pins): no per-path carve-out, no sandbox."""
        base, dashboard_dir, results_dir = server
        run_dir = results_dir / self.VALID_TS
        run_dir.mkdir()
        (run_dir / "nova.html").write_text("<html>report</html>")
        (dashboard_dir / "runs").symlink_to(results_dir)
        (dashboard_dir / "index.html").write_text("<html></html>")

        code, headers, body = get(base, f"/runs/{self.VALID_TS}/nova.html")

        assert code == 200
        assert b"report" in body
        assert headers["content-type"].startswith("text/html")
        assert headers["x-frame-options"] == "DENY"
        assert headers["content-security-policy"] == get(base, "/")[1]["content-security-policy"]
        csp = _parse_csp(headers["content-security-policy"])
        assert csp.get("script-src") == ["'self'"]
        assert "sandbox" not in csp

    @pytest.mark.parametrize(
        "path",
        [
            "/runs/../secret.html",                 # traversal out of runs/
            "/runs/evil/nova.html",                 # timestamp segment not a rally ts
            "/runs/20260612T120000Z/nova.json",     # wrong suffix
            "/runs/20260612T120000Z/no..dots.html", # name chars outside [a-z0-9_-]
            "/runs/20260612T120000Z/Nova.html",     # uppercase not in name class
            "/runs/20260612T1200Z/nova.html",       # malformed timestamp (too short)
            "/runs/20260612T120000Z/sub/nova.html", # extra path segment
            "/runs/nova.html",                      # missing timestamp segment
        ],
    )
    def test_disallowed_report_paths_are_blocked(self, server, path):
        base, dashboard_dir, results_dir = server
        # Materialize a real file at the traversal target / each bad path so the
        # denial is the allowlist's doing, not a missing file. Build it under whichever root
        # the (pre-normalization) path would resolve to.
        (dashboard_dir / "runs").symlink_to(results_dir)
        # The out-of-runs traversal target:
        (dashboard_dir / "secret.html").write_text("<html>secret</html>")
        # A real file at the literal good location (so the suffix/name cases are
        # not just 404s on a missing file):
        good_dir = results_dir / "20260612T120000Z"
        good_dir.mkdir(parents=True, exist_ok=True)
        (good_dir / "nova.json").write_text("{}")
        (good_dir / "nova.html").write_text("<html>ok</html>")
        (good_dir / "no..dots.html").write_text("<html>ok</html>")
        (good_dir / "Nova.html").write_text("<html>ok</html>")
        (good_dir / "sub").mkdir(exist_ok=True)
        (good_dir / "sub" / "nova.html").write_text("<html>ok</html>")
        # A real file under a NON-timestamp dir, so the bad-timestamp case is
        # denied by the allowlist rather than by a missing file.
        evil_dir = results_dir / "evil"
        evil_dir.mkdir(parents=True, exist_ok=True)
        (evil_dir / "nova.html").write_text("<html>evil</html>")

        code, _, _ = get(base, path)
        # The ".." guard rejects on the path alone (403, no file lookup); every
        # other denial is the allowlist's uniform 404, the same answer as for a
        # missing file, so status codes never reveal which files exist.
        expected = 403 if path == "/runs/../secret.html" else 404
        assert code == expected, f"{path} must not be served (got {code})"

    def test_report_symlink_escaping_results_root_is_blocked(self, server):
        """A run directory replaced by a symlink that escapes RESULTS_ROOT must
        be denied even though the path matches RUN_REPORT_RE, because the
        resolved target fails the is_relative_to(RESULTS_ROOT) containment
        check (mirrors test_symlink_pointing_outside_results_is_blocked)."""
        base, dashboard_dir, results_dir = server
        outside = dashboard_dir.parent / "outside_report.html"
        outside.write_text("<html>escaped</html>")
        runs_link = dashboard_dir / "runs"
        runs_link.symlink_to(results_dir)
        # results/<ts> is a directory containing a symlink whose target is
        # outside RESULTS_ROOT.
        run_dir = results_dir / self.VALID_TS
        run_dir.mkdir(parents=True)
        (run_dir / "nova.html").symlink_to(outside)

        code, _, _ = get(base, f"/runs/{self.VALID_TS}/nova.html")
        assert code == 404


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------

def _parse_csp(value):
    """Parse a Content-Security-Policy header into {directive: [tokens]}."""
    directives = {}
    for part in value.split(";"):
        tokens = part.split()
        if tokens:
            directives[tokens[0]] = tokens[1:]
    return directives


class TestSecurityHeaders:
    @pytest.mark.parametrize(
        ("header", "expected_value"),
        [
            ("x-frame-options", "DENY"),
            ("x-content-type-options", "nosniff"),
            # "1; mode=block" can itself be abused; modern guidance is 0.
            ("x-xss-protection", "0"),
        ],
    )
    def test_security_headers_present(self, server, header, expected_value):
        # The CSP itself is checked directive by directive below.
        base, dashboard_dir, _ = server
        (dashboard_dir / "index.html").write_text("<html></html>")
        _, headers, _ = get(base, "/")
        assert headers[header] == expected_value

    def test_csp_directives(self, server):
        """script-src must not permit inline scripts. style-src must KEEP
        'unsafe-inline' because the dashboard modules write inline style=""
        attributes via innerHTML."""
        base, dashboard_dir, _ = server
        (dashboard_dir / "index.html").write_text("<html></html>")
        _, headers, _ = get(base, "/")
        csp = _parse_csp(headers["content-security-policy"])

        assert csp.get("script-src") == ["'self'"]
        # style-src intentionally retains 'unsafe-inline'.
        assert "'unsafe-inline'" in csp.get("style-src", [])
        assert "'self'" in csp.get("style-src", [])
        # The fallback directive also stays locked to same-origin.
        assert csp.get("default-src") == ["'self'"]
        # These do not fall back to default-src.
        for directive in ("base-uri", "form-action", "frame-ancestors"):
            assert csp.get(directive) == ["'none'"], directive
        # No external origin (e.g. the old report CDNs) in any directive.
        assert not [t for tokens in csp.values() for t in tokens if "://" in t]


# ---------------------------------------------------------------------------
# Cache-Control headers
# ---------------------------------------------------------------------------

class TestCacheHeaders:
    def test_static_assets_have_max_age(self, server):
        """report.js: a script that is not one of the no-cache js/ modules."""
        base, dashboard_dir, _ = server
        (dashboard_dir / "report.js").write_text("// report")
        _, headers, _ = get(base, "/report.js")
        assert headers["cache-control"] == "public, max-age=300"

    def test_index_html_revalidates(self, server):
        """index.html must not outlive the no-cache modules it loads: a cached
        page could pair an old markup with new modules after a deploy."""
        base, dashboard_dir, _ = server
        (dashboard_dir / "index.html").write_text("<html></html>")
        for path in ("/", "/index.html"):
            _, headers, _ = get(base, path)
            assert headers["cache-control"] == "no-cache", path


def test_every_dashboard_module_is_served(server, monkeypatch):
    """Every module in dashboard/js/ is allowlisted (the set is built from the
    directory at startup), served with a JavaScript MIME type (browsers refuse
    a module script without one) and no-cache (imports carry no ?v=)."""
    base, _, _ = server
    real_root = Path(__file__).resolve().parent
    modules = [f"js/{p.name}" for p in (real_root / "js").iterdir() if p.suffix == ".js"]
    assert "js/main.js" in modules and len(modules) > 1
    # Load serve.py as it starts in the container (cwd = the dashboard). The
    # handler reads these globals per request, so re-pointing them after the
    # fixture started the server takes effect.
    monkeypatch.chdir(real_root)
    shipped = runpy.run_path(str(real_root / "serve.py"))
    for name in ("SERVE_ROOT", "DASHBOARD_MODULES", "ALLOWED_STATIC"):
        monkeypatch.setattr(serve, name, shipped[name])
    for module in sorted(modules):
        code, headers, _ = get(base, f"/{module}")
        assert code == 200, module
        assert headers["content-type"].startswith("text/javascript"), module
        assert headers["cache-control"] == "no-cache", module
    # Nothing else under js/ (e.g. the node package marker) is served.
    assert get(base, "/js/package.json")[0] == 404
