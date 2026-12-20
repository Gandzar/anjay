#!/usr/bin/env python3
"""Ringkas log build Gradle + hasil unit test menjadi:
  1. ringkasan Markdown (GITHUB_STEP_SUMMARY atau stdout)
  2. annotation GitHub (::error file=...,line=...) agar error muncul di baris kodenya
  3. build-logs/ERRORS.txt  (hanya baris penting; paling berguna untuk dikirim ke AI/teman)

Pemakaian: python3 scripts/ci_summarize.py [log_dir] [test_results_dir]
"""
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET

LOG_DIR = sys.argv[1] if len(sys.argv) > 1 else "build-logs"
TEST_DIR = sys.argv[2] if len(sys.argv) > 2 else "app/build/test-results"

KOTLIN_ERR = re.compile(r"^e: (?:file://)?(?P<file>/[^:]+?):(?P<line>\d+):(?P<col>\d+)\s+(?P<msg>.*)$")
KOTLIN_ERR_NOPOS = re.compile(r"^e: (?P<msg>.+)$")
JAVAC_ERR = re.compile(r"^(?P<file>/[^:\s]+\.(?:java|kt)):(?P<line>\d+): error: (?P<msg>.*)$")
XML_ERR = re.compile(r"^(?P<file>/[^:\s]+\.xml):(?P<line>\d+)(?::\d+)?: (?:AAPT: )?error: (?P<msg>.*)$")
TASK_FAILED = re.compile(r"^> Task (:\S+) FAILED")
WENT_WRONG = re.compile(r"^\* What went wrong:")
HINTS = [
    (re.compile(r"requires libraries and applications that depend on it to compile against version"),
     "Dependency butuh compileSdk lebih tinggi -> turunkan versi library atau naikkan compileSdk."),
    (re.compile(r"Could not resolve|Could not GET|Could not HEAD|Connection (?:timed out|reset)"),
     "Gagal mengunduh dependency (versi tidak ada / jaringan / repository salah)."),
    (re.compile(r"OutOfMemoryError|GC overhead|Java heap space|Daemon.*(?:disappeared|killed)"),
     "Kehabisan memori -> naikkan org.gradle.jvmargs / kotlin.daemon.jvmargs di gradle.properties."),
    (re.compile(r"Keystore file .* not found|keystore was tampered|Failed to read key"),
     "Masalah keystore/signing."),
    (re.compile(r"Duplicate class|Duplicate resources|2 files found with path"),
     "Ada class/resource ganda -> cek dependency & blok packaging.resources.excludes."),
    (re.compile(r"Unsupported class file major version|invalid source release|JAVA_HOME"),
     "Versi JDK tidak cocok (butuh JDK 17)."),
    (re.compile(r"License for package .* not accepted|licen[cs]e"),
     "Lisensi Android SDK belum diterima."),
    (re.compile(r"Type mismatch|Unresolved reference|None of the following candidates"),
     "Error kompilasi Kotlin (lihat daftar 'e:' di atas)."),
]


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except OSError:
        return []


def rel(path):
    ws = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    return os.path.relpath(path, ws) if path.startswith(ws) else path


def esc(msg):
    return msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def analyse_logs():
    errors, failed_tasks, wrong, hints = [], [], [], []
    seen = set()
    for log in sorted(glob.glob(os.path.join(LOG_DIR, "*.log"))):
        lines = read(log)
        name = os.path.basename(log)
        for i, ln in enumerate(lines):
            for rx, text in HINTS:
                if rx.search(ln) and text not in hints:
                    hints.append(text)
            m = KOTLIN_ERR.match(ln) or JAVAC_ERR.match(ln) or XML_ERR.match(ln)
            if m:
                key = (m["file"], m["line"], m["msg"])
                if key not in seen:
                    seen.add(key)
                    errors.append((rel(m["file"]), int(m["line"]), m["msg"].strip(), name))
                continue
            if ln.startswith("e: ") and not KOTLIN_ERR.match(ln):
                m2 = KOTLIN_ERR_NOPOS.match(ln)
                key = ("", 0, m2["msg"])
                if key not in seen:
                    seen.add(key)
                    errors.append(("", 0, m2["msg"].strip(), name))
            t = TASK_FAILED.match(ln)
            if t and t.group(1) not in failed_tasks:
                failed_tasks.append(t.group(1))
            if WENT_WRONG.match(ln):
                block = []
                for nxt in lines[i + 1:i + 14]:
                    if nxt.startswith("* Try:") or nxt.startswith("* Exception"):
                        break
                    if nxt.strip():
                        block.append(nxt.rstrip())
                wrong.append((name, block))
    return errors, failed_tasks, wrong, hints


def analyse_tests():
    total = failed = skipped = 0
    fails = []
    for xml in glob.glob(os.path.join(TEST_DIR, "**", "TEST-*.xml"), recursive=True):
        try:
            root = ET.parse(xml).getroot()
        except ET.ParseError:
            continue
        for tc in root.iter("testcase"):
            total += 1
            bad = tc.find("failure")
            if bad is None:
                bad = tc.find("error")
            if tc.find("skipped") is not None:
                skipped += 1
            if bad is not None:
                failed += 1
                text = (bad.get("message") or bad.text or "").strip().splitlines()
                fails.append((tc.get("classname", "?") + "." + tc.get("name", "?"),
                              text[0][:300] if text else ""))
    return total, failed, skipped, fails


def main():
    errors, failed_tasks, wrong, hints = analyse_logs()
    total, failed, skipped, test_fails = analyse_tests()

    out = []
    out.append("## Ringkasan build\n")
    if not (errors or failed_tasks or wrong or failed):
        out.append("Tidak ada error terdeteksi di log.\n")
    if failed_tasks:
        out.append("**Task gagal:** " + ", ".join(f"`{t}`" for t in failed_tasks) + "\n")
    if hints:
        out.append("**Kemungkinan penyebab:**\n")
        out += [f"- {h}" for h in hints]
        out.append("")
    if errors:
        out.append(f"### Error kompilasi ({len(errors)})\n")
        out.append("| File | Baris | Pesan |\n|---|---|---|")
        for f, ln, msg, _ in errors[:50]:
            out.append(f"| `{f or '-'}` | {ln or '-'} | {msg.replace('|', '/')[:240]} |")
        if len(errors) > 50:
            out.append(f"\n...dan {len(errors) - 50} error lain (lihat ERRORS.txt).")
        out.append("")
    if wrong:
        out.append("### Gradle: What went wrong\n")
        for name, block in wrong[:3]:
            out.append(f"`{name}`\n```\n" + "\n".join(block) + "\n```")
    if total:
        out.append(f"### Unit test: {total - failed - skipped} lulus, {failed} gagal, {skipped} dilewati\n")
        for n, m in test_fails[:30]:
            out.append(f"- `{n}` - {m}")
        out.append("")

    summary = "\n".join(out)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(summary + "\n")
    else:
        print(summary)

    for f, ln, msg, _ in errors[:40]:
        if f:
            print(f"::error file={f},line={ln}::{esc(msg)}")
        else:
            print(f"::error::{esc(msg)}")
    for n, m in test_fails[:20]:
        print(f"::error title=Unit test gagal::{esc(n + ' - ' + m)}")

    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "ERRORS.txt"), "w", encoding="utf-8") as fh:
        fh.write("FAILED TASKS: " + ", ".join(failed_tasks) + "\n\n")
        for f, ln, msg, name in errors:
            fh.write(f"[{name}] {f}:{ln}: {msg}\n")
        for name, block in wrong:
            fh.write(f"\n[{name}] What went wrong:\n" + "\n".join(block) + "\n")
        for n, m in test_fails:
            fh.write(f"\nTEST FAILED {n}: {m}\n")
        for h in hints:
            fh.write(f"\nHINT: {h}\n")


if __name__ == "__main__":
    main()
