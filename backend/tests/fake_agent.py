"""A tiny stand-in agent for tests: reads the prompt on stdin, replies on stdout."""

import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "echo"
prompt = sys.stdin.read()
if mode == "echo":
    last = prompt.rstrip().splitlines()[-1]
    for word in f"heard: {last}".split(" "):
        sys.stdout.write(word + " ")
        sys.stdout.flush()
        time.sleep(0.01)
elif mode == "utf8":
    data = "你好，客厅 🛋️".encode()
    for i in range(len(data)):
        sys.stdout.buffer.write(data[i : i + 1])
        sys.stdout.buffer.flush()
elif mode == "fail":
    sys.stderr.write("something broke\n")
    sys.exit(3)
elif mode == "sleep":
    time.sleep(30)
