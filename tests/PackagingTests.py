# Copyright (C) 2026 IbnMars
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional permissions: see EXCEPTIONS.md.
import importlib.util
import hashlib
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("package_release", ROOT / "tools/package_release.py")
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


class PackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / "build").mkdir(exist_ok=True)

    def test_storage_variants(self):
        for variant, dak in (("Home Cloud Storage", False), ("Home Cloud Storage - DAK", True)):
            with self.subTest(variant=variant):
                path = ROOT / "data/esp" / variant / package.PLUGIN_NAME
                package.validate_plugin(path, dak=dak)
                entries = {(kind, form): list(package.subrecords(payload))
                           for kind, form, payload in package.records(path.read_bytes())}
                self.assertIn((b"FULL", b"Storage\0"), entries[b"CONT", 0x01000808])
                perk = entries[b"PERK", 0x01000800]
                self.assertIn((b"EPFD", b"Storage\0"), perk)
                # Activation and the prompt each check IsSneaking == 0 or the DAK global != 1.
                conditions = []
                for kind, value in perk:
                    if kind == b"PRKE":
                        conditions.append([])
                    elif kind == b"CTDA":
                        check = struct.unpack_from("<B3xfH2xI", value)
                        if check[2] in (74, 286):
                            conditions[-1].append(check)
                expected = (0x20, 1.0, 74, 0x02000801) if dak else (0, 0.0, 286, 0)
                self.assertEqual(conditions, [[expected], [expected]])

    def test_installer_recommends_one_variant_without_locking_either(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            package.render_fomod(Path(temporary))
            config = ElementTree.parse(Path(temporary) / "ModuleConfig.xml").getroot()
        self.assertEqual([(dep.get("file"), dep.get("state")) for dep in config.find("moduleDependencies")],
                         [("Home Cloud Storage.esp", "Active"), (r"SKSE\Plugins\CraftingInventoryExtender.dll", "Missing")])
        group = config.find("installSteps/installStep/optionalFileGroups/group")
        self.assertEqual(group.get("type"), "SelectExactlyOne")
        plugins = group.findall("plugins/plugin")
        self.assertEqual([p.get("name") for p in plugins], ["Home Cloud Storage", "Home Cloud Storage - DAK"])
        self.assertEqual(plugins[0].findtext("description"), "")
        self.assertEqual(plugins[1].findtext("description"),
                         "Dynamic Activation Key version. It replaces the sneaking condition with the pressed "
                         "Shift key (Or whatever you have configured).")
        for state in ("Missing", "Inactive", "Active"):
            with self.subTest(state=state):
                options = []
                for plugin in plugins:
                    descriptor = plugin.find("typeDescriptor/dependencyType")
                    option = descriptor.find("defaultType").get("name")
                    for pattern in descriptor.findall("patterns/pattern"):
                        dependency = pattern.find("dependencies/fileDependency")
                        self.assertEqual(dependency.get("file"), "Dynamic Activation Key.esp")
                        if dependency.get("state") == state:
                            option = pattern.find("type").get("name")
                            break
                    options.append(option)
                self.assertEqual(options, ["Optional", "Recommended"] if state == "Active"
                                 else ["Recommended", "Optional"])

    def test_installer_keeps_licenses_outside_data(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            directory = Path(temporary)
            dll = directory / "fixture.dll"
            dll.write_bytes(b"MZ" + bytes(64))
            staging = package.build_staging(dll, directory / "staging")
            package.validate_staging(staging)
            config = ElementTree.parse(staging / "fomod/ModuleConfig.xml").getroot()
            self.assertEqual([folder.get("source") for folder in config.findall("requiredInstallFiles/folder")],
                             ["core"])
            self.assertTrue((staging / "licenses" / package.METADATA["id"] / "LICENSE").is_file())
            self.assertFalse((staging / "core/licenses").exists())
            self.assertFalse((staging / "core" / package.PLUGIN_NAME).exists())
            for plugin in config.findall(".//plugin"):
                source = plugin.find("files/folder").get("source").replace("\\", "/")
                self.assertEqual(source, "esp/" + plugin.get("name"))
                self.assertEqual((staging / source / package.PLUGIN_NAME).read_bytes(),
                                 (ROOT / "data" / source / package.PLUGIN_NAME).read_bytes())

    def test_rejects_unsafe_staging(self):
        with self.assertRaises(ValueError):
            package.build_staging(ROOT / "missing.dll", ROOT / "src")
        with self.assertRaises(ValueError):
            package.build_staging(ROOT / "missing.dll", ROOT / "build")
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            directory = Path(temporary) / "release"
            directory.mkdir()
            sentinel = directory / "keep.txt"
            sentinel.write_text("preserved")
            with self.assertRaises(ValueError):
                package.build_staging(ROOT / "missing.dll", directory)
            self.assertEqual(sentinel.read_text(), "preserved")

    def test_failed_zip_preserves_previous_archive(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            archive = Path(temporary) / "release.zip"
            archive.write_bytes(b"previous release")
            with self.assertRaises(FileNotFoundError):
                package.write_zip(archive, [(Path(temporary) / "missing", "missing")])
            self.assertEqual(archive.read_bytes(), b"previous release")
            self.assertEqual(list(Path(temporary).iterdir()), [archive])

    def test_failed_second_archive_keeps_previous_pair(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            directory = Path(temporary)
            runtime = directory / "runtime.zip"
            sources = directory / "sources.zip"
            runtime.write_bytes(b"previous runtime")
            sources.write_bytes(b"previous sources")
            fixture = directory / "fixture.txt"
            fixture.write_text("new content")
            with self.assertRaises(FileNotFoundError):
                package.write_archives([(runtime, [(fixture, "fixture.txt")]),
                                        (sources, [(directory / "missing", "missing")])])
            self.assertEqual(runtime.read_bytes(), b"previous runtime")
            self.assertEqual(sources.read_bytes(), b"previous sources")
            self.assertFalse(list(directory.glob(".release-*")))

    def test_failed_publish_restores_previous_pair(self):
        for existing in (True, False):
            with (self.subTest(existing=existing),
                  tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary):
                directory = Path(temporary)
                runtime = directory / "runtime.zip"
                sources = directory / "sources.zip"
                if existing:
                    runtime.write_bytes(b"previous runtime")
                    sources.write_bytes(b"previous sources")
                fixture = directory / "fixture.txt"
                fixture.write_text("new content")
                original = Path.replace

                def fail_second_publish(path, destination):
                    if destination == sources:
                        raise OSError("simulated publish failure")
                    return original(path, destination)

                with patch.object(Path, "replace", fail_second_publish):
                    with self.assertRaises(OSError):
                        package.write_archives([(runtime, [(fixture, "fixture.txt")]),
                                                (sources, [(fixture, "fixture.txt")])])
                if existing:
                    self.assertEqual(runtime.read_bytes(), b"previous runtime")
                    self.assertEqual(sources.read_bytes(), b"previous sources")
                else:
                    self.assertFalse(runtime.exists())
                    self.assertFalse(sources.exists())
                self.assertFalse(list(directory.glob(".release-*")))

    def test_failed_restore_preserves_recovery_files(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            directory = Path(temporary)
            runtime = directory / "runtime.zip"
            sources = directory / "sources.zip"
            runtime.write_bytes(b"previous runtime")
            sources.write_bytes(b"previous sources")
            fixture = directory / "fixture.txt"
            fixture.write_text("new content")
            original = Path.replace
            runtime_attempts = 0

            def fail_publish_and_restore(path, destination):
                nonlocal runtime_attempts
                if destination == sources:
                    raise OSError("simulated publish failure")
                if destination == runtime:
                    runtime_attempts += 1
                    if runtime_attempts == 2:
                        raise OSError("simulated restore failure")
                return original(path, destination)

            with patch.object(Path, "replace", fail_publish_and_restore):
                with self.assertRaises(RuntimeError):
                    package.write_archives([(runtime, [(fixture, "fixture.txt")]),
                                            (sources, [(fixture, "fixture.txt")])])
            recovery = list(directory.glob(".release-*"))
            self.assertEqual(len(recovery), 1)
            self.assertEqual((recovery[0] / "previous/runtime.zip").read_bytes(), b"previous runtime")
            self.assertEqual((recovery[0] / "previous/sources.zip").read_bytes(), b"previous sources")

    def test_dependency_download_checks_digest_before_replacing(self):
        with tempfile.TemporaryDirectory(prefix="package-test-", dir=ROOT / "build") as temporary:
            archive = Path(temporary) / "dependency.tar.gz"
            payload = b"pinned dependency source"
            checksum = hashlib.sha256(payload).hexdigest()
            with patch.object(package, "urlopen", return_value=io.BytesIO(payload)):
                package.download_source(archive, "https://example.invalid/source", checksum)
            self.assertEqual(archive.read_bytes(), payload)
            with patch.object(package, "urlopen", return_value=io.BytesIO(b"wrong source")):
                with self.assertRaises(ValueError):
                    package.download_source(archive, "https://example.invalid/source", checksum)
            self.assertEqual(archive.read_bytes(), payload)
            self.assertEqual(list(Path(temporary).iterdir()), [archive])

    def test_source_archive_is_self_contained(self):
        files = dict((name, path) for path, name in package.source_files())
        for name in ("project.json", "CMakeLists.txt", ".gitattributes",
                     "data/esp/Home Cloud Storage/" + package.PLUGIN_NAME,
                     "data/esp/Home Cloud Storage - DAK/" + package.PLUGIN_NAME,
                     "data/core/HomeCloudStorageExtended_FLM.ini",
                     "tools/package_release.py", "packaging/fomod/ModuleConfig.xml.in",
                     "src/CraftingSession.cpp", "tests/CraftingTests.cpp",
                     "licenses/scie/LICENSE.txt", "licenses/commonlibsse-ng/COPYING.txt"):
            self.assertIn(name, files)
        for name in files:
            self.assertFalse(name.startswith(("build/", "build-tools/", "dist/", "dependencies/")))
            self.assertNotIn(Path(name).suffix, (".dll", ".pdb", ".pch", ".obj"))


if __name__ == "__main__":
    unittest.main()
