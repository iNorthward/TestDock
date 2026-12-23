"""改动行分类：行号按新文件算，提交不同报错，没有数据不当成没执行。用虚构的文件，不依赖任何项目。"""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import _platform_paths
from trust_kit import coverage
from trust_kit.coverage import Measurement, Unusable

A, B = "a" * 40, "b" * 40
DIFF = """diff --git a/src/One.java b/src/One.java
index 1..2 100644
--- a/src/One.java
+++ b/src/One.java
@@ -3 +2,0 @@ class One {
-    removed();
@@ -10,2 +9,3 @@ class One {
-    old();
--- not a header
+    first();
+++ b/src/Fake.java
+    third();
@@ -40,0 +41 @@
+    // note
\\ No newline at end of file
diff --git a/src/Gone.java b/src/Gone.java
--- a/src/Gone.java
+++ /dev/null
@@ -1,2 +0,0 @@
-class Gone {
-}
"""


def data(lines, missing=()):
    return {"lines": lines, "missing": list(missing)}


def measurement(files, diff=DIFF, **changes):
    return Measurement(**{**dict(tested=B, start=A, end=B, diff=diff, files=files), **changes})


class ChangedLinesTests(unittest.TestCase):
    def test_new_file_numbers_and_deleted_lines(self):
        self.assertEqual(
            coverage.changed_lines(DIFF),
            {"src/One.java": {9: "    first();", 10: "++ b/src/Fake.java", 11: "    third();", 41: "    // note"}},
        )

    def test_context_lines_are_not_changes(self):
        diff = "--- a/x\n+++ b/x\n@@ -1,3 +1,4 @@\n one\n+two\n three\n-four\n+five\n"
        self.assertEqual(coverage.changed_lines(diff), {"x": {2: "two", 4: "five"}})

    def test_numbers_match_a_real_git_diff(self):
        with tempfile.TemporaryDirectory() as folder:

            def git(*args):
                command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
                return subprocess.run(command, cwd=folder, check=True, capture_output=True, text=True).stdout

            file = Path(folder) / "f.txt"
            git("init", "-q")
            old = ["line %d" % n for n in range(1, 31)]
            file.write_text("\n".join(old))
            git("add", ".")
            git("commit", "-qm", "1")
            new = old[2:10] + ["\u2028odd\x0c", "added"] + old[10:20] + ["changed"] + old[21:]
            file.write_text("\n".join(new))
            for context in ("0", "3"):
                found = coverage.changed_lines(git("diff", "-U" + context))
                self.assertEqual(found, {"f.txt": {9: "\u2028odd\x0c", 10: "added", 21: "changed"}})


class ReportTests(unittest.TestCase):
    def row(self, files, **changes):
        return coverage.build(measurement(files, **changes))["files"][0]

    def test_three_kinds_and_partial(self):
        row = self.row({"src/One.java": data({9: [0, 4, 1, 3], 10: [3, 0, 2, 0], 11: [2, 5, 0, 0], 12: [1, 0, 0, 0]})})
        self.assertEqual(
            (row["executed"], [item["line"] for item in row["missed"]], row["noCode"], row["noData"]),
            ([9, 11], [10], [41], []),
        )
        self.assertEqual(
            [(item["line"], item["why"]) for item in row["partial"]],
            [(9, "4 个分支有 1 个没走到"), (11, "行内有一部分代码没执行")],
        )
        self.assertEqual(row["missed"][0]["text"], "++ b/src/Fake.java")

    def test_missing_data_is_never_reported_as_missed(self):
        row = self.row({})
        self.assertEqual((row["executed"], row["missed"], row["noCode"], len(row["noData"])), ([], [], [], 4))
        # 装了这个文件的进程有一个没交数据：执行到的仍然算，没执行到的下不了结论。
        row = self.row({"src/One.java": data({9: [0, 1, 0, 0], 10: [1, 0, 0, 0]}, ["second"])})
        self.assertEqual(
            (row["executed"], row["missed"], [item["line"] for item in row["noData"]], row["noCode"]),
            ([9], [], [10], [11, 41]),
        )

    def test_other_commit_is_refused(self):
        with self.assertRaisesRegex(Unusable, "行号对不上"):
            coverage.build(measurement({"src/One.java": data({9: [0, 1, 0, 0]})}, tested=A))

    def test_markdown_shows_gaps_cases_and_limits(self):
        text = coverage.markdown(
            coverage.build(
                measurement(
                    {"src/One.java": data({9: [0, 1, 1, 1], 10: [1, 0, 0, 0]})},
                    gaps=["second 没有写出"],
                    cases={"C-1": {"passed": 2, "failed": 1}},
                )
            )
        )
        for part in (
            B,
            "second 没有写出",
            "C-1：failed 1 次，passed 2 次",
            "   10  ++ b/src/Fake.java",
            "2 个分支有 1 个没走到",
            "不等于断言查过",
        ):
            self.assertIn(part, text)
        self.assertIn("查不到运行历史", coverage.markdown(coverage.build(measurement({}))))
        self.assertIn("没有记录", coverage.markdown(coverage.build(measurement({}, cases={}))))
        self.assertIn("没写进运行历史的执行", text)


class CommandTests(unittest.TestCase):
    def run_main(self, measure, text="x..y"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = coverage.main(measure, ["--range", text])
        return code, out.getvalue(), err.getvalue()

    def test_writes_both_reports(self):
        with tempfile.TemporaryDirectory() as folder:
            seen = []
            code, out, _ = self.run_main(
                lambda start, end, args: seen.append((start, end)) or (measurement({}), folder)
            )
            self.assertEqual((code, seen), (0, [("x", "y")]))
            self.assertEqual(
                json.loads((Path(folder) / "report.json").read_text(encoding="utf-8"))["summary"]["noData"], 4
            )
            self.assertIn("没有数据 4", out)
            self.assertTrue((Path(folder) / "report.md").is_file())

    def test_missing_report_folder_is_created(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "new" / "reports"
            code, _, _ = self.run_main(lambda *_: (measurement({}), target))
            self.assertEqual((code, sorted(path.name for path in target.iterdir())), (0, ["report.json", "report.md"]))

    def test_unusable_data_leaves_no_report(self):
        with tempfile.TemporaryDirectory() as folder:
            code, _, err = self.run_main(lambda *_: (measurement({}, tested=A), folder))
            self.assertEqual((code, list(Path(folder).iterdir())), (3, []))
            self.assertIn("没有生成报告", err)

    def test_range_needs_both_ends(self):
        for text in ("x", "x..", "..y", "x...y"):
            with self.subTest(text), self.assertRaises(SystemExit):
                self.run_main(None, text)


if __name__ == "__main__":
    unittest.main()
