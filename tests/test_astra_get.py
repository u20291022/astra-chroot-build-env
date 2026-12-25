#!/usr/bin/env python3
# Тесты astra-get: определение системы сборки, пресеты и сборка Chromium/GN
# на фейковых репозиториях (без сети и без настоящего Chromium).
# Запуск: python3 -m unittest discover -s tests -v   (или python3 tests/test_astra_get.py)

import importlib.util
import os
import shutil
import shlex
import struct
import subprocess
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

_loader = SourceFileLoader("astra_get", os.path.join(ROOT, "bin", "astra-get"))
_spec = importlib.util.spec_from_loader("astra_get", _loader)
ag = importlib.util.module_from_spec(_spec)
_loader.exec_module(ag)


def write_file(base, rel, content="", mode=0o644):
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    if mode & 0o111:
        os.chmod(p, mode)
    return p


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="astra-get-detect-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def touch(self, *rels):
        for r in rels:
            write_file(self.dir, r)

    def test_chromium_patchset(self):
        # репозиторий в стиле ungoogled-chromium: патчи + загрузчик tarball, не исходники
        self.touch("downloads.ini", "flags.gn", "pruning.list", "domain_regex.list",
                   "domain_substitution.list", "patches/series", "utils/downloads.py")
        self.assertEqual(ag.detect_build_system(self.dir), "chromium")

    def test_chromium_needs_patches_dir(self):
        self.touch("downloads.ini", "flags.gn", "utils/downloads.py")
        self.assertIsNone(ag.detect_build_system(self.dir))

    def test_chromium_beats_other_markers(self):
        self.touch("downloads.ini", "flags.gn", "patches/series", "utils/downloads.py",
                   "Makefile", "Cargo.toml")
        self.assertEqual(ag.detect_build_system(self.dir), "chromium")

    def test_gn_project(self):
        self.touch("BUILD.gn")
        self.assertEqual(ag.detect_build_system(self.dir), "gn")

    def test_gn_ignores_gclient_checkout(self):
        # полный checkout Chromium из git (DEPS в корне): GN-сборкой одного его не собрать
        self.touch("BUILD.gn", "DEPS")
        self.assertIsNone(ag.detect_build_system(self.dir))

    def test_existing_systems_unchanged(self):
        cases = [
            (("Cargo.toml",), "cargo"),
            (("go.mod",), "go"),
            (("meson.build",), "meson"),
            (("CMakeLists.txt",), "cmake"),
            (("configure.ac",), "autotools"),
            (("Makefile",), "make"),
            (("package.json",), None),  # без bin — не Node-программа
        ]
        for files, want in cases:
            d = tempfile.mkdtemp(prefix="astra-get-detect-")
            self.addCleanup(shutil.rmtree, d, True)
            for r in files:
                write_file(d, r)
            if files == ("package.json",):
                write_file(d, "package.json", '{"name": "x"}')
            self.assertEqual(ag.detect_build_system(d), want, files)


class PresetTest(unittest.TestCase):
    def test_hiddify_forces_chroot_library_path(self):
        opts, extra, notes = ag.detect_options("", {"feats": set()}, "hiddify-app", "")
        self.assertIn("--env", opts)
        ld = opts[opts.index("--env") + 1]
        self.assertTrue(ld.startswith("LD_LIBRARY_PATH=@CHROOT@/usr/lib/x86_64-linux-gnu"))
        self.assertIn("@APP@/lib", ld)

    def test_ungoogled_chromium_preset(self):
        name, src, rx = ag.preset_for("ungoogled-chromium")
        self.assertEqual(name, "ungoogled-chromium")
        self.assertEqual(src, "github-src:ungoogled-software/ungoogled-chromium")
        # регулярка специально не совпадает ни с одним файлом релиза: релизов под Linux нет
        self.assertEqual(ag.pick_assets([("ungoogled-chromium.tar.gz", "u")], rx), [])

    def test_build_systems_text_mentions_chromium(self):
        self.assertIn("ungoogled-chromium", ag.BUILD_SYSTEMS_TEXT)
        self.assertIn("GN", ag.BUILD_SYSTEMS_TEXT)

    def test_toolchain_chromium(self):
        pkgs = [pk for _, pk in ag.TOOLCHAIN["chromium"]]
        for pk in ("python3", "git", "curl", "ninja-build", "clang", "nodejs", "gperf", "golang-go"):
            self.assertIn(pk, pkgs)


class InstallerScriptTest(unittest.TestCase):
    def test_go_shared_objects_keep_chroot_rpath(self):
        with open(os.path.join(ROOT, "bin", "install-binary-from-build-env"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertIn('if is_go "$dest" && [ "$k" = exe ]; then', text)
        self.assertNotIn('if is_go "$dest"; then', text)

    def test_hiddify_cli_wrapper_uses_chroot_loader(self):
        with tempfile.TemporaryDirectory() as root:
            tree = os.path.join(root, "app")
            chroot = os.path.join(root, "chroot")
            os.makedirs(tree)
            shutil.copy("/bin/true", os.path.join(tree, "HiddifyCli"))
            interp = ag.elf_interpreter(os.path.join(tree, "HiddifyCli"))
            loader = os.path.join(chroot, interp.lstrip("/"))
            os.makedirs(os.path.dirname(loader))
            log = os.path.join(root, "loader-args")
            write_file(root, os.path.relpath(loader, root),
                       "#!/bin/sh\nprintf '%s\\n' \"$@\" > %s\n" % ("%s", shlex.quote(log)),
                       mode=0o755)

            self.assertTrue(ag.wrap_hiddify_cli(tree, chroot))
            result = subprocess.run([os.path.join(tree, "HiddifyCli"), "--version"],
                                    capture_output=True, text=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            args = open(log).read().splitlines()
            self.assertEqual(args[0], "--library-path")
            self.assertIn(os.path.join(chroot, "usr/lib/x86_64-linux-gnu"), args[1])
            self.assertEqual(args[2], os.path.join(tree, ".HiddifyCli.abe-real"))
            self.assertEqual(args[3], "--version")


class ElfTest(unittest.TestCase):
    def test_static_pie_is_executable(self):
        with tempfile.TemporaryDirectory() as tree:
            path = os.path.join(tree, "bat")
            ident = bytearray(64)
            ident[:16] = b"\x7fELF\x02\x01\x01\x00" + bytes(8)
            ident[16:18] = struct.pack("<H", 3)  # ET_DYN
            ident[32:40] = struct.pack("<Q", 64)  # phoff
            ident[52:54] = struct.pack("<H", 64)
            ident[54:56] = struct.pack("<H", 56)
            ident[56:58] = struct.pack("<H", 1)
            phdr = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, 64, 64, 0x1000)
            with open(path, "wb") as f:
                f.write(ident)
                f.write(phdr)
            os.chmod(path, 0o755)

            self.assertEqual(ag.elf_info(path), ([], True))
            self.assertIn("bat", ag.scan_tree(tree)["exes"])

    def test_static_pie_with_dynamic_section_is_executable(self):
        with tempfile.TemporaryDirectory() as tree:
            path = os.path.join(tree, "bat")
            ident = bytearray(64)
            ident[:16] = b"\x7fELF\x02\x01\x01\x00" + bytes(8)
            ident[16:18] = struct.pack("<H", 3)
            ident[32:40] = struct.pack("<Q", 64)
            ident[52:54] = struct.pack("<H", 64)
            ident[54:56] = struct.pack("<H", 56)
            ident[56:58] = struct.pack("<H", 2)
            load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, 256, 256, 0x1000)
            dynamic = struct.pack("<IIQQQQQQ", 2, 6, 176, 176, 176, 32, 32, 8)
            entries = struct.pack("<qQ", 5, 0x100) + struct.pack("<qQ", 0, 0)
            with open(path, "wb") as f:
                f.write(ident)
                f.write(load)
                f.write(dynamic)
                f.write(bytes(176 - 64 - 56 - 56))
                f.write(entries)
            os.chmod(path, 0o755)

            self.assertEqual(ag.elf_info(path), ([], True))
            self.assertIn("bat", ag.scan_tree(tree)["exes"])


class ScanTest(unittest.TestCase):
    def make_gles_app(self, tree):
        os.makedirs(os.path.join(tree, "share", "applications"))
        executable = os.path.join(tree, "hiddify")
        shutil.copy("/bin/true", executable)
        with open(executable, "ab") as f:
            f.write(b"\0libGLESv2.so.2\0")
        os.chmod(executable, 0o755)
        return executable

    def test_detects_gles_loaded_with_dlopen(self):
        with tempfile.TemporaryDirectory() as tree:
            self.make_gles_app(tree)

            scan = ag.scan_tree(tree)

            self.assertIn("gpu", scan["feats"])

    def test_installs_gles_runtime_for_gpu_apps(self):
        with tempfile.TemporaryDirectory() as tree:
            self.make_gles_app(tree)
            job = SimpleNamespace(name="hiddify", work=tree, log=os.path.join(tree, "log"),
                                  chroot=os.path.join(tree, "chroot"))
            installed_groups = []
            def capture_missing(job, tree, scan, depends=()):
                installed_groups.extend(depends)
                return []

            with mock.patch.object(ag, "resolve_missing", side_effect=capture_missing), \
                    mock.patch.object(ag, "install_tree") as install:
                ag.finish_tree_install(job, tree, "url:test", "1", "", None, cleanup=False)

            self.assertIn(["libgles2"], installed_groups)
            self.assertIn("--gpu", install.call_args.args[2])


class DebTest(unittest.TestCase):
    def test_extract_deb_preserves_opt_app_libraries(self):
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "package.deb")
            dest = os.path.join(work, "unpacked")
            open(path, "wb").close()

            def fake_run_env(args, cwd=None):
                app = os.path.join(dest, "opt", "happ")
                os.makedirs(os.path.join(app, "bin"))
                os.makedirs(os.path.join(app, "lib"))
                shutil.copy("/bin/true", os.path.join(app, "bin", "Happ"))
                open(os.path.join(app, "lib", "libQt6Core.so.6"), "wb").close()

            with mock.patch.object(ag, "run_env", side_effect=fake_run_env):
                root = ag.extract(path, dest, "happ")
            self.assertEqual(root, os.path.join(dest, "opt", "happ"))
            self.assertTrue(os.path.isfile(os.path.join(root, "lib", "libQt6Core.so.6")))

    def test_extract_deb_uses_build_env(self):
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "package.deb")
            dest = os.path.join(work, "unpacked")
            open(path, "wb").close()

            def fake_run_env(args, cwd=None):
                self.assertEqual(args, ["dpkg-deb", "-x", path, dest])
                self.assertEqual(cwd, dest)
                os.makedirs(os.path.join(dest, "usr", "bin"))

            with mock.patch.object(ag, "run_env", side_effect=fake_run_env):
                self.assertEqual(ag.extract(path, dest, "sample"), os.path.join(dest, "usr"))

    def test_deb_output_uses_build_env_and_cleans_temporary_output(self):
        with tempfile.TemporaryDirectory(prefix="astra-get deb-") as work:
            path = os.path.join(work, "package file.deb")
            open(path, "wb").close()

            def fake_run_env(args, cwd=None):
                self.assertEqual(args[:2], ["bash", "-c"])
                self.assertIn("dpkg-deb -f", args[2])
                self.assertIn(shlex.quote(path), args[2])
                output = shlex.split(args[2].rsplit(" > ", 1)[1])[0]
                with open(output, "wb") as f:
                    f.write(b"libexample1\n")

            with mock.patch.object(ag, "run_env", side_effect=fake_run_env):
                self.assertEqual(ag.deb_output(path, ["-f", path, "Depends"]), b"libexample1\n")
            self.assertEqual(os.listdir(work), ["package file.deb"])


@unittest.skipUnless(shutil.which("bash"), "нужен bash")
class BuildScriptTest(unittest.TestCase):
    def test_build_sh_syntax(self):
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(ag.BUILD_SH)
            path = f.name
        self.addCleanup(os.remove, path)
        r = subprocess.run(["bash", "-n", path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def run_build_sh(self, src, work, name, system, stubbin, opt):
        script = os.path.join(work, ".build.sh")
        with open(script, "w") as f:
            f.write(ag.BUILD_SH)
        env = {"PATH": stubbin + os.pathsep + "/usr/bin:/bin",
               "HOME": work, "SRC": src, "WORK": work, "NAME": name,
               "SYSTEM": system, "BUILD_ENV_OPT": opt}
        return subprocess.run(["bash", script], env=env, capture_output=True, text=True)

    def test_chromium_fake_repo(self):
        """Весь конвейер chromium на фейковом ungoogled-репозитории с заглушками."""
        base = tempfile.mkdtemp(prefix="astra-get-chromium-")
        self.addCleanup(shutil.rmtree, base, True)
        src = os.path.join(base, "src")
        work = os.path.join(base, "job")
        stubbin = os.path.join(base, "stubbin")
        opt = os.path.join(base, "opt")
        for d in (src, work, stubbin):
            os.makedirs(d)

        write_file(src, "downloads.ini", "[chromium]\n")
        write_file(src, "flags.gn", 'google_api_key=""\n')
        write_file(src, "pruning.list", "some/binary\n")
        write_file(src, "domain_regex.list", "googleapis\n")
        write_file(src, "domain_substitution.list", "example.com\n")
        write_file(src, "patches/series", "0001.patch\n")
        write_file(src, "utils/prune_binaries.py", "#!/usr/bin/env python3\n", 0o755)
        write_file(src, "utils/patches.py", "#!/usr/bin/env python3\n", 0o755)
        write_file(src, "utils/domain_substitution.py", "#!/usr/bin/env python3\n", 0o755)
        # downloads.py: unpack создаёт дерево исходников Chromium с заглушками инструментов
        downloads_py = FAKE_DOWNLOADS_PY.replace("FAKE_BOOTSTRAP_REPR", repr(FAKE_BOOTSTRAP))
        write_file(src, "utils/downloads.py", downloads_py, 0o755)
        # curl подменяет rustup-установщик; ninja ничего не делает (файлы создаёт фейковый gn)
        write_file(stubbin, "curl", FAKE_CURL, 0o755)
        write_file(stubbin, "ninja", "#!/bin/sh\nexit 0\n", 0o755)

        r = self.run_build_sh(src, work, "ungoogled-chromium", "chromium", stubbin, opt)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("@@built", r.stdout)

        tree = os.path.join(work, "stage", opt.lstrip("/"), "ungoogled-chromium")
        self.assertTrue(os.path.isfile(os.path.join(tree, "chrome")))
        self.assertTrue(os.path.isfile(os.path.join(tree, "chrome_sandbox")))
        self.assertTrue(os.path.isfile(os.path.join(tree, "resources.pak")))
        self.assertTrue(os.path.isfile(os.path.join(tree, "locales/en-US.pak")))
        # служебные каталоги сборки в программу не попадают
        self.assertFalse(os.path.exists(os.path.join(tree, "obj")))
        self.assertFalse(os.path.exists(os.path.join(tree, "args.gn")))
        # команда программы — ссылка на chrome рядом с ресурсами
        link = os.path.join(tree, "bin", "ungoogled-chromium")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), "../chrome")
        # ярлык из desktop.template Chromium с подставленным именем
        desk = os.path.join(tree, "share/applications/ungoogled-chromium.desktop")
        with open(desk) as f:
            self.assertIn("Exec=ungoogled-chromium", f.read())
        self.assertTrue(os.path.isfile(os.path.join(tree, "share/pixmaps/ungoogled-chromium.png")))
        # args.gn: флаги репозитория + portablelinux-параметры
        csrc = os.path.join(work, "build/src")
        with open(os.path.join(csrc, "out/Default/args.gn")) as f:
            args_gn = f.read()
        self.assertIn('google_api_key=""', args_gn)
        self.assertIn('target_cpu = "x64"', args_gn)
        self.assertIn("use_sysroot=true", args_gn)
        # адреса серверов загрузки после domain substitution возвращены настоящие
        with open(os.path.join(csrc, "build/linux/sysroot_scripts/sysroots.json")) as f:
            self.assertIn("commondatastorage.googleapis.com", f.read())
        # штампы есть: повторная попытка (цикл доустановки зависимостей) не применит патчи заново
        self.assertTrue(os.path.isfile(os.path.join(work, ".chromium-unpacked")))
        self.assertTrue(os.path.isfile(os.path.join(work, ".chromium-patched")))

        r2 = self.run_build_sh(src, work, "ungoogled-chromium", "chromium", stubbin, opt)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertNotIn("downloads.py retrieve", r2.stdout)

    def test_gn_fake_project(self):
        base = tempfile.mkdtemp(prefix="astra-get-gn-")
        self.addCleanup(shutil.rmtree, base, True)
        src = os.path.join(base, "src")
        work = os.path.join(base, "job")
        stubbin = os.path.join(base, "stubbin")
        opt = os.path.join(base, "opt")
        for d in (src, work, stubbin):
            os.makedirs(d)
        write_file(src, "BUILD.gn", 'executable("hello") {}\n')
        write_file(src, "flags.gn", "is_debug=false\n")
        write_file(stubbin, "gn",
                   "#!/bin/sh\nmkdir -p \"$2\"\ncp /bin/true \"$2/hello\"\nchmod +x \"$2/hello\"\n", 0o755)
        write_file(stubbin, "ninja",
                   "#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = install ] && exit 1; done\nexit 0\n", 0o755)

        r = self.run_build_sh(src, work, "hello", "gn", stubbin, opt)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tree = os.path.join(work, "stage", opt.lstrip("/"), "hello")
        self.assertTrue(os.path.isfile(os.path.join(tree, "bin/hello")))
        with open(os.path.join(src, "_abe/args.gn")) as f:
            self.assertIn("is_debug=false", f.read())


FAKE_DOWNLOADS_PY = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if "unpack" in args:
    out = args[-1]
    def w(p, c, m=0o644):
        p = os.path.join(out, p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(c)
        if m & 0o111:
            os.chmod(p, m)
    w("tools/clang/scripts/update.py",
      "#!/usr/bin/env python3\nimport os\nos.makedirs('third_party/llvm-build/Release+Asserts/bin', exist_ok=True)\n"
      "p='third_party/llvm-build/Release+Asserts/bin/clang'\nopen(p,'w').write('x')\nos.chmod(p,0o755)\n", 0o755)
    w("tools/rust/update_rust.py",
      "#!/usr/bin/env python3\nCRUBIT_REVISION = '0123456789abcdef0123456789abcdef01234567'\n"
      "import os\nos.makedirs('third_party/rust-toolchain/bin', exist_ok=True)\n"
      "p='third_party/rust-toolchain/bin/rustc'\nopen(p,'w').write('x')\nos.chmod(p,0o755)\n", 0o755)
    w("build/linux/sysroot_scripts/sysroots.json",
      '{"url": "https://commondatastorage.9oo91eapis.qjz9zk/x"}\n')
    w("build/linux/sysroot_scripts/install-sysroot.py", "#!/usr/bin/env python3\n", 0o755)
    w("tools/gn/bootstrap/bootstrap.py", "#!/usr/bin/env python3\n" + FAKE_BOOTSTRAP_REPR, 0o755)
    w("chrome/installer/linux/common/desktop.template",
      "[Desktop Entry]\nName=@@MENUNAME@@\nExec=@@desktop_exec@@ %U\nIcon=@@desktop_icon@@\n")
    w("chrome/app/theme/chromium/product_logo_256.png", "PNGFAKE")
    # crubit «уже собран» — блок с cargo пропускается
    w("third_party/rust-toolchain/crubit/bin/cc_bindings_from_rs", "x", 0o755)
print("downloads.py", " ".join(args))
'''

FAKE_BOOTSTRAP = r'''
import os, sys
out = sys.argv[sys.argv.index("-o") + 1]
os.makedirs(os.path.dirname(out), exist_ok=True)
gn = ("#!/bin/sh\n"
      "if [ \"$1\" = gen ]; then\n"
      "  mkdir -p \"$2/obj\" \"$2/locales\"\n"
      "  for x in chrome chrome_sandbox chromedriver libffmpeg.so; do cp /bin/true \"$2/$x\"; done\n"
      "  echo pak > \"$2/resources.pak\"; echo icu > \"$2/icudtl.dat\"; echo x > \"$2/locales/en-US.pak\"\n"
      "  echo obj > \"$2/obj/junk.o\"\n"
      "fi\n")
open(out, "w").write(gn)
os.chmod(out, 0o755)
'''

FAKE_CURL = r'''#!/bin/sh
cat <<'EOS'
#!/bin/sh
mkdir -p "$RUSTUP_HOME/bin" "$RUSTUP_HOME/toolchains/stable-x86_64-unknown-linux-gnu/lib/rustlib/x86_64-unknown-linux-gnu/lib"
printf '#!/bin/sh\nexit 0\n' > "$RUSTUP_HOME/bin/rustup"
printf '#!/bin/sh\nif [ "$1" = --version ]; then echo "rustc 1.90.0 (fake)"; exit 0; fi\nif [ "$1" = --print ]; then echo x86_64-unknown-linux-gnu; exit 0; fi\nexit 0\n' > "$RUSTUP_HOME/bin/rustc"
printf '#!/bin/sh\nexit 0\n' > "$RUSTUP_HOME/bin/cargo"
chmod +x "$RUSTUP_HOME/bin/rustup" "$RUSTUP_HOME/bin/rustc" "$RUSTUP_HOME/bin/cargo"
EOS
'''


if __name__ == "__main__":
    unittest.main(verbosity=2)
