"""Run Python code for the proof of a fix, in a container of run-tests.sh or run.sh.

    /usr/local/bin/python3 -I -u run_python.py find <file> <name>
    /usr/local/bin/python3 -I -u run_python.py test <file> <name>
    /usr/local/bin/python3 -I -u run_python.py script <file>

Runs with the Python of the image and not with the one that polars-bio is installed
for, because code in an installed wheel can start with Python and can take the place
of pytest. The exit codes are those that run-tests.sh explains, or that of the script.

A process that ends with 0 proves nothing: the tested code may have ended it. So this
program gets a random word on its standard input, and writes it to a file after every
case of the test has passed, or after the script has come to its end with 0.
"""

import os
import sys
import traceback
import types

SOURCE = "/repro/source"
END = "/tmp/bug-pipeline-end"
PROGRAMS = "/opt/polars-bio/bin"
PACKAGES = "/opt/polars-bio/lib/python{}.{}/site-packages".format(*sys.version_info)

NOT_FOUND, NOT_RUN, NOT_IMPORTED = 2, 3, 4


def read_word():
    word = sys.stdin.readline()
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    return word


def write_word(word):
    try:
        with open(END, "w") as end:
            end.write(word)
    except OSError as e:  # nothing is proven, but nothing has failed either
        print("The end of the program could not be recorded:", e)


def use_polars_bio():
    """After the standard library, before the packages of the image.

    Files with the ending .pth are not read. Programs that the code starts use the other
    Python, as they would without this file.
    """
    sys.executable = f"{PROGRAMS}/python"
    os.environ["PATH"] = f"{PROGRAMS}:{os.environ['PATH']}"
    first = next(i for i, path in enumerate(sys.path) if path.endswith("site-packages"))
    sys.path.insert(first, PACKAGES)


def run_script(file):
    word = read_word()
    use_polars_bio()
    main = types.ModuleType("__main__")
    main.__file__ = file
    sys.modules["__main__"] = main
    sys.argv[:] = [file]
    with open(file, "rb") as f:
        code = compile(f.read(), file, "exec", dont_inherit=True)
    try:
        exec(code, main.__dict__)
    except SystemExit as e:
        if e.code not in (None, 0):
            raise
    write_word(word)
    return 0


def run_pytest(mode, file, name):
    word = read_word() if mode == "test" else ""

    import pytest

    use_polars_bio()
    sys.path.append(SOURCE)
    test = f"{file}::{name}"

    class Watch:
        def __init__(self):
            self.items = []
            self.passed = set()  # (test, phase)
            self.started = self.failed = self.skipped = self.not_imported = False

        def pytest_collectreport(self, report):
            self.not_imported |= report.failed
            self.skipped |= report.skipped

        def pytest_collection_finish(self, session):
            self.items = [item.nodeid for item in session.items]

        def pytest_runtest_logstart(self):
            self.started = True

        def pytest_runtest_logreport(self, report):
            # `wasxfail`: the test is marked as one that may fail.
            if report.skipped or hasattr(report, "wasxfail"):
                self.skipped = True
            elif report.failed:
                self.failed = True
            else:
                self.passed.add((report.nodeid, report.when))

        def found(self):
            """One test with all its cases, and not the tests of a class."""
            return bool(self.items) and all(
                item == test or item.startswith(f"{test}[") for item in self.items
            )

        def all_passed(self):
            wanted = {(item, when) for item in self.items for when in ("setup", "call", "teardown")}
            return self.found() and self.passed == wanted

    watch = Watch()
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    options = ["-c", os.devnull, "--rootdir", SOURCE, "-p", "no:cacheprovider", "-v"]
    if mode == "find":
        options.append("--collect-only")
    code = pytest.main([*options, test], plugins=[watch])

    if mode == "find":
        if watch.not_imported:
            return NOT_IMPORTED
        if watch.found():
            return 0
        return NOT_RUN if watch.skipped and not watch.items else NOT_FOUND
    if watch.started and (watch.failed or (code and not watch.skipped)):
        return 1
    if code == 0 and not watch.skipped and watch.all_passed():
        write_word(word)
    return 0


def main():
    mode, *arguments = sys.argv[1:]
    if mode == "script":
        return run_script(*arguments)
    try:
        return run_pytest(mode, *arguments)
    except Exception:
        # A mistake here is no failure of the test. Without the word, 0 is no pass.
        traceback.print_exc()
        return 1 if mode == "find" else 0


if __name__ == "__main__":
    sys.exit(main())
