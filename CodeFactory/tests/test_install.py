"""Onboarding a project: stack detection, the generated factory/ folder, and project discovery.
Run: python3 -m unittest discover -s CodeFactory/tests -v"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CF_ROOT / "scripts"))
from cf import config, install, paths  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git_repo(root: Path, branches=("main",), origin="https://github.com/acme/widget.git") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / "README.md").write_text("x\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True, env=GIT_ENV)
    for b in branches:
        if b != "main":
            subprocess.run(["git", "-C", str(root), "branch", b], check=True)
    if origin:
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", origin], check=True)
    return root


def xcodeproj(root: Path, name: str, platform: str, scheme: bool = True, synchronized: bool = True) -> Path:
    proj = root / f"{name}.xcodeproj"
    proj.mkdir(parents=True)
    body = f"SDKROOT = {platform};\n" + ("PBXFileSystemSynchronizedRootGroup;\n" if synchronized else "")
    (proj / "project.pbxproj").write_text(body)
    if scheme:
        schemes = proj / "xcshareddata" / "xcschemes"
        schemes.mkdir(parents=True)
        (schemes / f"{name}.xcscheme").write_text("<Scheme/>")
    return proj


class DetectStack(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def project(self, *names):
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        for n in names:
            (root / n).write_text("")
        return root

    def test_ios_app_from_xcode_project(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        xcodeproj(root, "App", "iphoneos")
        stack, facts = install.detect(root)
        self.assertEqual(stack, "ios")
        self.assertEqual(facts["scheme"], "App")
        self.assertEqual(facts["project"], "App.xcodeproj")

    def test_macos_app_when_no_iphone_sdk(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        xcodeproj(root, "Mac", "macosx")
        self.assertEqual(install.detect(root)[0], "macos")

    def test_swift_package(self):
        self.assertEqual(install.detect(self.project("Package.swift"))[0], "swift")

    def test_android_needs_gradlew_and_settings(self):
        self.assertEqual(install.detect(self.project("settings.gradle.kts", "gradlew"))[0], "android")
        self.assertEqual(install.detect(self.project("settings.gradle.kts"))[0], "generic")

    def test_node_python_go_rust_and_generic(self):
        self.assertEqual(install.detect(self.project("package.json"))[0], "node")
        self.assertEqual(install.detect(self.project("pyproject.toml"))[0], "python")
        self.assertEqual(install.detect(self.project("go.mod"))[0], "go")
        self.assertEqual(install.detect(self.project("Cargo.toml"))[0], "rust")
        self.assertEqual(install.detect(self.project("notes.txt"))[0], "generic")


class GeneratedFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_android_gate_never_mentions_apple_tools(self):
        root = git_repo(self.tmp / "droid", origin="https://github.com/acme/droid.git")
        (root / "settings.gradle.kts").write_text("")
        (root / "gradlew").write_text("#!/bin/sh\n")
        install.install(str(root))
        checks = (root / "factory" / "checks.sh").read_text()
        self.assertIn("./gradlew", checks)
        for apple in ["xcodebuild", "swiftlint", "xcrun", "-destination", "simulator"]:
            self.assertNotIn(apple, checks.lower(), apple)
        cfg = json.loads((root / "factory" / "factory.config.json").read_text())
        self.assertEqual(cfg["stack"], "android")
        allowed = " ".join(cfg["runner"]["extra_args"])
        self.assertIn("Bash(./gradlew:*)", allowed)
        self.assertNotIn("xcodebuild", allowed)
        self.assertEqual(cfg["test_registration"], [])

    def test_ios_gate_uses_the_project_scheme_and_no_file_registration_when_synchronized(self):
        root = git_repo(self.tmp / "ios", origin="https://github.com/acme/app.git", branches=("develop",))
        xcodeproj(root, "App", "iphoneos", synchronized=True)
        install.install(str(root))
        checks = (root / "factory" / "checks.sh").read_text()
        self.assertIn('SCHEME="${FACTORY_SCHEME:-App}"', checks)
        self.assertIn('-project "$PROJECT_FILE"', checks)
        self.assertNotIn("__", checks)
        cfg = json.loads((root / "factory" / "factory.config.json").read_text())
        self.assertEqual(cfg["github"]["base_branch"], "develop")
        self.assertEqual(cfg["github"]["repo"], "acme/app")
        self.assertEqual(cfg["test_registration"], [])

    def test_ios_gate_registers_test_files_when_the_project_lists_them(self):
        root = git_repo(self.tmp / "ios2")
        xcodeproj(root, "App", "iphoneos", synchronized=False)
        (root / "AppTests").mkdir()
        (root / "AppTests" / "A.swift").write_text("")
        install.install(str(root))
        cfg = json.loads((root / "factory" / "factory.config.json").read_text())
        self.assertEqual(cfg["test_registration"],
                         [{"files": "AppTests/*.swift", "project": "App.xcodeproj/project.pbxproj"}])

    def test_wrapper_runs_the_controller_for_its_project(self):
        root = git_repo(self.tmp / "node")
        (root / "package.json").write_text('{"scripts": {"test": "x"}}')
        install.install(str(root))
        checks = (root / "factory" / "checks.sh").read_text()
        self.assertIn("has_script", checks)
        wrapper = root / "factory" / "bin" / "factory"
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertIn(str(CF_ROOT / "scripts" / "factory.py"), wrapper.read_text())

    def test_existing_factory_files_are_kept_unless_forced(self):
        root = git_repo(self.tmp / "keep")
        (root / "package.json").write_text("{}")
        install.install(str(root))
        checks = root / "factory" / "checks.sh"
        checks.write_text("#!/usr/bin/env bash\necho mine\n")
        out = install.install(str(root))
        self.assertIn("keep   factory/checks.sh", out)
        self.assertEqual(checks.read_text(), "#!/usr/bin/env bash\necho mine\n")
        install.install(str(root), force=True)
        self.assertIn("has_script", checks.read_text())

    def test_dry_run_writes_nothing(self):
        root = git_repo(self.tmp / "dry")
        out = install.install(str(root), dry_run=True)
        self.assertIn("dry run", out)
        self.assertFalse((root / "factory").exists())
        self.assertFalse((root / ".claude").exists())

    def test_links_into_claude_and_ignores_worktrees(self):
        root = git_repo(self.tmp / "links")
        install.install(str(root))
        skill = root / ".claude" / "skills" / "code-factory"
        self.assertTrue(skill.is_symlink())
        self.assertEqual(skill.resolve(), (CF_ROOT / "skills" / "code-factory").resolve())
        self.assertTrue((root / ".claude" / "agents" / "factory-builder.md").is_symlink())
        self.assertIn(".worktrees/", (root / ".gitignore").read_text().splitlines())

    def test_refuses_a_folder_that_is_not_a_git_repo(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(install.InstallError):
            install.install(str(plain))

    def test_github_remote_forms(self):
        self.assertEqual(install.github_repo("https://github.com/acme/app.git"), "acme/app")
        self.assertEqual(install.github_repo("git@github.com:acme/app.git"), "acme/app")
        self.assertEqual(install.github_repo("https://gitlab.com/acme/app.git"), "")


class ProjectDiscovery(unittest.TestCase):
    def run_in(self, cwd: Path, code: str, env_extra=None) -> str:
        env = {k: v for k, v in os.environ.items() if k != "CODEFACTORY_PROJECT"}
        env.update(env_extra or {})
        out = subprocess.run([sys.executable, "-c", code], cwd=str(cwd), env=env,
                             capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_finds_the_project_from_a_subfolder_and_sets_its_state(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        (tmp / "factory").mkdir()
        (tmp / "factory" / "factory.config.json").write_text("{}")
        (tmp / "Sources").mkdir()
        code = ("import sys; sys.path.insert(0, %r); from cf import paths; "
                "print(paths.PROJECT); print(paths.CONFIG); print(paths.JOBS)") % str(CF_ROOT / "scripts")
        lines = self.run_in(tmp / "Sources", code).splitlines()
        self.assertEqual(lines[0], str(tmp))
        self.assertEqual(lines[1], str(tmp / "factory" / "factory.config.json"))
        self.assertEqual(lines[2], str(tmp / "factory" / ".state" / "jobs"))

    def test_environment_variable_names_the_project(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        (tmp / "factory").mkdir()
        (tmp / "factory" / "factory.config.json").write_text("{}")
        code = ("import sys; sys.path.insert(0, %r); from cf import paths; print(paths.PROJECT)")
        out = self.run_in(Path(tempfile.gettempdir()), code % str(CF_ROOT / "scripts"),
                          {"CODEFACTORY_PROJECT": str(tmp)})
        self.assertEqual(out, str(tmp))

    def test_cli_refuses_to_run_without_a_project(self):
        env = {k: v for k, v in os.environ.items() if k != "CODEFACTORY_PROJECT"}
        res = subprocess.run([sys.executable, str(CF_ROOT / "scripts" / "factory.py"), "status"],
                             cwd=tempfile.mkdtemp(), env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn("factory/factory.config.json", res.stderr)
        self.assertIn("CODEFACTORY_PROJECT", res.stderr)

    def test_help_works_without_a_project(self):
        env = {k: v for k, v in os.environ.items() if k != "CODEFACTORY_PROJECT"}
        res = subprocess.run([sys.executable, str(CF_ROOT / "scripts" / "factory.py"), "--help"],
                             cwd=tempfile.mkdtemp(), env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)


class ParallelDefaults(unittest.TestCase):
    def test_claude_runner_keeps_three(self):
        cfg = json.loads((install.TEMPLATES / "project-config.json").read_text())
        self.assertEqual(config.default_parallel_subtasks(cfg), 3)

    def test_local_build_model_defaults_to_one(self):
        cfg = {"stages": {"build": {"model": "local:qwen"}}}
        self.assertEqual(config.default_parallel_subtasks(cfg), 1)

    def test_local_specialist_defaults_to_one(self):
        cfg = {"stages": {"build": {"model": "claude-sonnet-5-5"}},
               "agents": {"catalog": {"x": {"model": "local:qwen"}}}}
        self.assertEqual(config.default_parallel_subtasks(cfg), 1)


class TargetRepo(unittest.TestCase):
    def test_project_mode_target_is_the_project_root(self):
        saved = paths.PROJECT
        try:
            paths.PROJECT = Path("/tmp/some-project")
            self.assertEqual(config.target_repo({"target_repo": "/elsewhere"}), "/tmp/some-project")
        finally:
            paths.PROJECT = saved


class TemplatesMatchTheirStacks(unittest.TestCase):
    def test_every_stack_has_a_checks_template(self):
        for name, info in install.STACKS.items():
            self.assertTrue((install.TEMPLATES / "checks" / info["checks"]).exists(), name)

    def test_only_apple_stacks_use_xcode_or_simulator(self):
        for name, info in install.STACKS.items():
            text = (install.TEMPLATES / "checks" / info["checks"]).read_text()
            if name not in ("ios", "macos"):
                self.assertNotIn("xcodebuild", text, name)
                self.assertNotIn("simulator", text.lower(), name)


class FreshProjectState(unittest.TestCase):
    def test_board_is_written_before_any_state_folder_exists(self):
        from cf import state
        saved = paths.BOARD
        tmp = Path(tempfile.mkdtemp())
        try:
            paths.BOARD = tmp / ".state" / "BOARD.md"
            state.render_board()
            self.assertTrue(paths.BOARD.exists())
        finally:
            paths.BOARD = saved


if __name__ == "__main__":
    unittest.main()
