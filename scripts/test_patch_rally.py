"""Tests for scripts/patch_rally.py: a patch that applies nothing must fail the
image build, never ship an unpatched Rally silently."""
from __future__ import annotations

import re

import pytest

import patch_rally as pr


@pytest.mark.parametrize("content,min_count,error", [
    (None, 1, FileNotFoundError),                  # target file gone
    ("x = something_else()\n", 1, pr.PatchError),  # pattern matches nothing
    ("x = old()\ny = keep()\n", 2, pr.PatchError),  # some call sites moved upstream
])
def test_patch_file_fails_when_too_little_applies(tmp_path, content, min_count, error):
    target = tmp_path / "m.py"
    if content is not None:
        target.write_text(content)
    with pytest.raises(error):
        pr.patch_file(str(target), r"old\(\)", "new()", min_count=min_count)


def test_patch_file_refuses_a_result_that_does_not_compile(tmp_path):
    target = tmp_path / "m.py"
    target.write_text("x = old()\n")
    with pytest.raises(SyntaxError):
        pr.patch_file(str(target), r"old\(\)", "new(")
    assert target.read_text() == "x = old()\n"


def test_inject_goes_after_a_multiline_import(tmp_path):
    target = tmp_path / "runner.py"
    target.write_text('"""doc\nfrom here import nothing\n"""\nimport os\n'
                      "from a import (\n    b,\n    c,\n)\n\nX = 1\n")
    pr.inject_after_imports(str(target), "INJECTED = True", requires="os")
    text = target.read_text()
    compile(text, str(target), "exec")
    assert text.index("INJECTED = True") > text.index("    c,\n)")
    assert text.index("INJECTED = True") < text.index("X = 1")


def test_inject_accepts_a_submodule_import(tmp_path):
    target = tmp_path / "runner.py"
    target.write_text("import multiprocessing.queues\n")
    pr.inject_after_imports(str(target), "multiprocessing.x()", requires="multiprocessing")
    assert target.read_text().count("multiprocessing.x()") == 1


def test_inject_refuses_a_result_that_does_not_compile(tmp_path):
    target = tmp_path / "runner.py"
    target.write_text("import multiprocessing\nreturn\n")
    with pytest.raises(SyntaxError):
        pr.inject_after_imports(str(target), "multiprocessing.x()", requires="multiprocessing")


@pytest.mark.parametrize("content", [
    "X = 1\n",                                     # no imports at all
    "import os\nimport multiprocessing as mp\n",   # required name not bound
    "import os as multiprocessing\n",              # name bound to another module
    "import multiprocessing.queues as multiprocessing\n",  # bound to a submodule
    "import multiprocessing\nimport os as multiprocessing\n",  # rebound later
    "try:\n    import multiprocessing\nexcept ImportError:\n    pass\n",
])
def test_inject_fails_unless_the_required_module_is_imported(tmp_path, content):
    target = tmp_path / "runner.py"
    target.write_text(content)
    with pytest.raises(pr.PatchError):
        pr.inject_after_imports(str(target), "multiprocessing.x()", requires="multiprocessing")


@pytest.mark.parametrize("content,error", [
    (None, FileNotFoundError),         # target file gone
    ("def broken(:\n", SyntaxError),   # target does not parse
])
def test_inject_fails_on_a_missing_or_broken_target(tmp_path, content, error):
    target = tmp_path / "runner.py"
    if content is not None:
        target.write_text(content)
    with pytest.raises(error, match="runner.py"):  # the message names the target
        pr.inject_after_imports(str(target), "multiprocessing.x()", requires="multiprocessing")


# The matched lines of each target in the pinned rally / rally-openstack
# release, at their pinned match counts.
FIXTURES = {
    "rally/task/runner.py": "import multiprocessing\nimport time\n",
    "rally_openstack/common/services/identity/keystone_v3.py":
        "f(name=username, password=password,\n  domain=domain_id, enabled=enabled)\n"
        "g(name=username, password=password, x=1)\n",
    "rally_openstack/common/services/identity/keystone_v2.py":
        "password = password or str(uuid.uuid4())\n",
    "rally_openstack/task/contexts/keystone/users.py":
        "password = (str(uuid.uuid4())\n            + 'x')\n",
    "rally_openstack/task/scenarios/keystone/basic.py":
        "password = self.generate_random_name()\n"
        + "self.admin_keystone.create_user(name, **kwargs)\n" * 4,
}


def _site_packages(tmp_path, monkeypatch, fixtures):
    for rel, text in fixtures.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    monkeypatch.setattr(pr, "SITE_PACKAGES", str(tmp_path))


def test_main_applies_every_patch(tmp_path, monkeypatch):
    _site_packages(tmp_path, monkeypatch, FIXTURES)
    pr.main()
    read = lambda rel: (tmp_path / rel).read_text()  # noqa: E731
    assert "set_start_method('fork', force=True)" in read("rally/task/runner.py")
    v3 = read("rally_openstack/common/services/identity/keystone_v3.py")
    assert v3.count("password=(password or") == 2
    assert '"ignore_change_password_upon_first_use": True, "ignore_password_expiry": True' in v3
    assert "secrets" in read("rally_openstack/common/services/identity/keystone_v2.py")
    assert "secrets" in read("rally_openstack/task/contexts/keystone/users.py")
    basic = read("rally_openstack/task/scenarios/keystone/basic.py")
    assert basic.count('password=kwargs.pop("password"') == 4
    assert 'password = "".join(' in basic


def test_generated_password_has_every_character_class():
    password = eval(pr._STRONG_PWD_EXPR)  # a constant of ours, stdlib only
    assert re.fullmatch(r"[A-Z][a-z][0-9][!@#$%^&*][0-9a-f]{16}", password)


def test_main_fails_when_a_call_site_moved(tmp_path, monkeypatch):
    fixtures = dict(FIXTURES)
    rel = "rally_openstack/task/scenarios/keystone/basic.py"
    fixtures[rel] = fixtures[rel].replace("create_user(name, **kwargs)", "create(name)", 1)
    _site_packages(tmp_path, monkeypatch, fixtures)
    with pytest.raises(pr.PatchError):
        pr.main()
