import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.request import HTTPRedirectHandler

from scripts import sync_catalog


FEED = "https://provenance-emu.com/apps.json"
OLD_PROVENANCE = "com.provenance-emu.provenance"
NEW_PROVENANCE = "org.provenance-emu.provenance"
ICUBE = "com.joemattiello.iCube"
IFLY = "com.provenance.ifly"
GEN1 = "com.theboisclub.gen1recompplusplus"
MELO = "com.stossy11.MeloCafe"
MANUAL = "com.spotify.client"
GEN1_API = "https://api.github.com/repos/bryanthaboi/gen1recomp/releases/latest"
MELO_API = "https://api.github.com/repos/stossy11/MeloCafe/releases/latest"
GEN1_IPA = "https://github.com/bryanthaboi/gen1recomp/releases/download/v0.4.9/gen1recomp.ipa"


def version(number):
    return {"version": number, "downloadURL": f"https://example.org/{number}.ipa", "size": 1}


def app(bundle, *versions):
    return {"bundleIdentifier": bundle, "versions": list(versions)}


class GitHubReleaseAuthenticationTests(unittest.TestCase):
    def request_for(self, url, token):
        response = io.BytesIO(b"{}")
        with (
            patch.dict(os.environ, {"CATALOG_GITHUB_TOKEN": token}),
            patch.object(sync_catalog.urllib.request, "urlopen", return_value=response) as urlopen,
        ):
            self.assertEqual(sync_catalog.fetch_json(url), {})
        return urlopen.call_args.args[0]

    def test_only_configured_release_api_receives_the_token(self):
        self.assertEqual(self.request_for(GEN1_API, "test-only").get_header("Authorization"), "Bearer test-only")
        for url in (FEED, GEN1_IPA, "https://api.github.com/repos/other/project/releases/latest"):
            with self.subTest(url=url):
                self.assertIsNone(self.request_for(url, "test-only").get_header("Authorization"))

    def test_redirect_does_not_forward_token(self):
        request = self.request_for(GEN1_API, "test-only")
        redirected = HTTPRedirectHandler().redirect_request(request, None, 302, "Found", {}, FEED)
        self.assertIsNone(redirected.get_header("Authorization"))

    def test_no_token_is_required_for_local_use(self):
        self.assertIsNone(self.request_for(GEN1_API, "").get_header("Authorization"))


class SyncCatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.source = root / "source.json"
        self.summary = root / "summary.md"
        self.output = root / "output"
        self.original = {"name": "Catálogo de prueba", "apps": [
            app(OLD_PROVENANCE, version("1.0")),
            app(ICUBE, version("2.0"), version("1.0")),
            app(IFLY, version("1.0")),
            app(GEN1, version("0.4.6"), version("0.4.5")),
            app(MELO, version("1.1")),
            {**app(MANUAL, version("9.0")), "localizedDescription": "Edición manual"},
        ]}
        self.source.write_text(json.dumps(self.original, ensure_ascii=False), encoding="utf-8")
        self.original_bytes = self.source.read_bytes()
        self.remote = {
            FEED: {"apps": [
                app(NEW_PROVENANCE, version("2.0")),
                app(ICUBE, version("3.0"), version("2.0")),
                app(IFLY, {**version("2.0"), "downloadURL": "http://example.org/rejected.ipa"}),
                app(MANUAL, version("10.0")),
            ]},
            GEN1_API: {
                "tag_name": "v0.4.9",
                "published_at": "2026-12-04T16:41:13Z",
                "assets": [{
                    "name": "gen1recomp-0.4.9-ios.ipa",
                    "browser_download_url": GEN1_IPA,
                    "size": 42,
                }],
            },
            MELO_API: {"tag_name": "1.2", "assets": []},
        }
        self.audit = {
            "bundleIdentifier": GEN1, "supportsIpadFamily": True, "size": 42,
            "version": "0.4.9", "buildVersion": "409", "minOSVersion": "15.0",
        }

    def sync(self, publish, exit_error=None):
        env = {
            "PUBLISH_UPDATE": str(publish).lower(),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
        }
        printed = io.StringIO()
        self.output.write_text("", encoding="utf-8")
        github = {key: sync_catalog.GITHUB_RELEASES[key] for key in (GEN1, MELO)}
        with (
            patch.dict(os.environ, env),
            patch.multiple(
                sync_catalog, SOURCE=self.source, FEEDS=[(FEED, {OLD_PROVENANCE, ICUBE, IFLY})],
                GITHUB_RELEASES=github,
            ),
            patch.object(sync_catalog, "fetch_json", side_effect=self.remote.__getitem__),
            patch.object(sync_catalog, "inspect", return_value=self.audit),
            redirect_stdout(printed),
        ):
            if exit_error:
                with self.assertRaisesRegex(SystemExit, exit_error):
                    sync_catalog.main()
            else:
                sync_catalog.main()
        return json.loads(printed.getvalue())

    def test_partial_publish_preserves_failed_and_manual_apps_and_version_history(self):
        report = self.sync(publish=True)
        previous = sync_catalog.app_map(self.original)
        current = sync_catalog.app_map(json.loads(self.source.read_text(encoding="utf-8")))
        for bundle in (OLD_PROVENANCE, IFLY, MELO, MANUAL):
            self.assertEqual(current[bundle], previous[bundle])
        self.assertNotIn(NEW_PROVENANCE, current)
        self.assertEqual([v["version"] for v in current[ICUBE]["versions"]], ["3.0", "2.0", "1.0"])
        self.assertEqual([v["version"] for v in current[GEN1]["versions"]], ["0.4.9", "0.4.6", "0.4.5"])
        self.assertEqual({e.split(":")[0] for e in report["errors"]}, {OLD_PROVENANCE, IFLY, MELO})
        self.assertEqual(self.output.read_text(), "changed=true\n")
        self.assertIn("Revisión parcial", self.summary.read_text(encoding="utf-8"))
        self.assertFalse(self.source.with_name("source.json.tmp").exists())

        updated_bytes = self.source.read_bytes()
        report = self.sync(publish=True)
        self.assertFalse(report["changed"])
        self.assertEqual(self.source.read_bytes(), updated_bytes)
        self.assertEqual(self.output.read_text(), "changed=false\n")

    def test_dry_run_reports_the_update_without_writing(self):
        report = self.sync(publish=False)
        self.assertEqual({r["bundleIdentifier"] for r in report["results"] if r["status"] == "UPDATE"}, {ICUBE, GEN1})
        self.assertEqual(self.source.read_bytes(), self.original_bytes)
        self.assertEqual(self.output.read_text(), "changed=false\n")

    def test_unreachable_feed_does_not_block_independent_release(self):
        del self.remote[FEED]
        report = self.sync(publish=True)
        self.assertEqual([r["bundleIdentifier"] for r in report["results"]], [GEN1])
        self.assertEqual(self.output.read_text(), "changed=true\n")

    def test_unverified_ipa_and_no_usable_feed_fail_without_writing(self):
        del self.remote[FEED]
        self.audit["bundleIdentifier"] = "com.example.unexpected"
        report = self.sync(publish=True, exit_error="No se pudo comprobar ninguna app")
        self.assertFalse(report["results"])
        self.assertEqual(len(report["errors"]), 3)
        self.assertEqual(self.source.read_bytes(), self.original_bytes)
        self.assertEqual(self.output.read_text(), "changed=false\n")


if __name__ == "__main__":
    unittest.main()
