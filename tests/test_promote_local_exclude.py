"""Checks that promote-candidates.sh excludes private local/ lists."""
import datetime
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
CRON = REPO / "cron"
SCRIPT = CRON / "promote-candidates.sh"


def filter_program():
    """Extract the second (threshold) awk program from promote-candidates.sh."""
    text = SCRIPT.read_text()
    marker = 'awk -v threshold="$threshold"'
    start = text.index("function trim(s)", text.index(marker))
    end = text.index("' \"$counts\" > \"$additions\"", start)
    return text[start:end].rstrip()


def supports_linux_dates():
    probe = subprocess.run(["date", "-d", "2026-01-01", "+%s"],
                           text=True, capture_output=True)
    if probe.returncode != 0:
        return False
    awk = subprocess.run(
        ["awk", 'BEGIN { print mktime("2026 1 1 00 00 00") }'],
        text=True, capture_output=True)
    return awk.returncode == 0 and awk.stdout.strip().isdigit()


class PromoteFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.program = filter_program()

    def run_filter(self, candidates, target="", local_white=None,
                   local_grey=None, threshold=50):
        paths = {}
        for name, text in (("target", target), ("white", local_white),
                           ("grey", local_grey)):
            if text is None:
                paths[name] = Path("/dev/null")
                continue
            path = self.root / f"{name}.txt"
            path.write_text(text)
            paths[name] = path
        result = subprocess.run(
            ["awk",
             "-v", f"threshold={threshold}",
             "-v", f"targetfile={paths['target']}",
             "-v", f"local_white={paths['white'] or '/dev/null'}",
             "-v", f"local_grey={paths['grey'] or '/dev/null'}",
             self.program],
            input=candidates, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return {line.split("\t")[0] for line in result.stdout.splitlines() if line}

    def test_local_lists_block_root_subdomains_without_false_positives(self):
        promoted = self.run_filter(
            "zhourunsh.com\t100\n"
            "www.zhourunsh.com\t90\n"
            "WWW.ZHOURUNSH.COM\t85\n"
            "notzhourunsh.com\t80\n"
            "zhourunsh.com.evil.net\t70\n"
            "other.example\t60\n",
            local_white="# private\n  Domain:Zhourunsh.com   # root and children\n\n",
            local_grey="local-only.example\n")
        self.assertEqual(promoted, {"notzhourunsh.com", "zhourunsh.com.evil.net",
                                    "other.example"})

    def test_both_local_files_are_exclusions_for_both_targets(self):
        white_target = self.run_filter(
            "grey.example\t100\n",
            target="domain:in-white.example\n",
            local_white="domain:white.example\n",
            local_grey="domain:grey.example\n")
        self.assertEqual(white_target, set())
        grey_target = self.run_filter(
            "white.example\t100\n",
            target="domain:in-grey.example\n",
            local_white="domain:white.example\n",
            local_grey="domain:grey.example\n")
        self.assertEqual(grey_target, set())

    def test_full_prefix_matches_exactly_only(self):
        promoted = self.run_filter(
            "exact.example\t100\n"
            "www.exact.example\t90\n"
            "EXACT.EXAMPLE\t80\n",
            local_white="full:Exact.Example\n")
        self.assertEqual(promoted, {"www.exact.example"})

    def test_bare_domain_rules_match_root_and_children(self):
        promoted = self.run_filter(
            "bare.example\t100\n"
            "a.b.bare.example\t90\n"
            "bare.example.org\t80\n",
            local_grey="  BARE.example  \n")
        self.assertEqual(promoted, {"bare.example.org"})

    def test_missing_or_empty_local_files_are_silent(self):
        promoted = self.run_filter(
            "keep.example\t100\n", local_white=None, local_grey="\n# only comment\n")
        self.assertEqual(promoted, {"keep.example"})
        self.assertFalse((self.root / "missing-white.txt").exists())
        self.assertFalse((self.root / "missing-grey.txt").exists())

    def test_existing_target_rules_still_apply(self):
        promoted = self.run_filter(
            "known.example\t100\n"
            "new.example\t100\n"
            "domain-rule.example\t100\n",
            target="full:known.example\ndomain:domain-rule.example\n")
        self.assertEqual(promoted, {"new.example"})

    def test_threshold_still_filters_low_counts(self):
        promoted = self.run_filter(
            "low.example\t49\n"
            "high.example\t50\n", threshold=50)
        self.assertEqual(promoted, {"high.example"})


@unittest.skipUnless(supports_linux_dates(),
                     "needs date -d and awk mktime (Linux/BusyBox target)")
class PromoteScriptEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mos = self.root / "mos"
        shutil.copytree(CRON, self.mos / "cron")
        (self.mos / "my").mkdir()
        (self.mos / "tmp").mkdir()
        self.today = datetime.date.today().isoformat()
        self.env = dict(os.environ)
        self.env.update({
            "MOSDNS_ROOT": str(self.mos),
            "OUT_DIR": str(self.mos / "tmp"),
            "MY_DIR": str(self.mos / "my"),
            "MOSDNS_MY_MODE": "1",
            "MOSDNS_PROMOTE_ENABLED": "1",
            "MOSDNS_PROMOTE_DIRECT_THRESHOLD": "50",
            "MOSDNS_PROMOTE_PROXY_THRESHOLD": "50",
        })

    def seed_candidates(self, direct_domains, proxy_domains):
        for name, domains in (("not-in-list-direct.txt", direct_domains),
                              ("not-in-list-proxy.txt", proxy_domains)):
            lines = [f"# === {self.today} ==="]
            lines += [f"{domain} # count=100" for domain in domains]
            (self.mos / "tmp" / name).write_text("\n".join(lines) + "\n")

    def run_script(self):
        return subprocess.run(["sh", str(self.mos / "cron" / "promote-candidates.sh")],
                              env=self.env, text=True, capture_output=True, timeout=30)

    def test_script_promotes_normally_without_creating_local(self):
        self.seed_candidates(["public-direct.example"], ["public-proxy.example"])
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        whitelist = (self.mos / "my" / "whitelist.txt").read_text()
        greylist = (self.mos / "my" / "greylist.txt").read_text()
        self.assertIn("domain:public-direct.example", whitelist)
        self.assertIn("domain:public-proxy.example", greylist)
        self.assertFalse((self.mos / "local").exists())

    def test_script_honours_local_exclusion_files(self):
        local = self.mos / "local"
        local.mkdir()
        (local / "whitelist.txt").write_text(
            "# private\nDomain:Private.Example  # root and children\n")
        (local / "greylist.txt").write_text("full:exact.example\n")
        self.seed_candidates(
            ["private.example", "www.private.example", "exact.example",
             "keep-direct.example"],
            ["sub.private.example", "exact.example", "keep-proxy.example"])
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        whitelist = (self.mos / "my" / "whitelist.txt").read_text()
        greylist = (self.mos / "my" / "greylist.txt").read_text()
        for blocked in ("private.example", "www.private.example", "exact.example"):
            self.assertNotIn(blocked, whitelist)
            self.assertNotIn(blocked, greylist)
        self.assertIn("domain:keep-direct.example", whitelist)
        self.assertIn("domain:keep-proxy.example", greylist)


    def test_script_treats_empty_local_files_as_empty_exclusion(self):
        local = self.mos / "local"
        local.mkdir()
        (local / "whitelist.txt").write_bytes(b"")
        (local / "greylist.txt").write_bytes(b"")
        self.seed_candidates(["empty-direct.example"], ["empty-proxy.example"])
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("domain:empty-direct.example",
                      (self.mos / "my" / "whitelist.txt").read_text())
        self.assertIn("domain:empty-proxy.example",
                      (self.mos / "my" / "greylist.txt").read_text())
        self.assertEqual((local / "whitelist.txt").read_bytes(), b"")
        self.assertEqual((local / "greylist.txt").read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
