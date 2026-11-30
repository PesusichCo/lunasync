#!/bin/bash
# Double-click launcher for macOS.
# Finds a Python whose Tk is 8.6 or newer.  Apple's built-in Tk 8.5 is from
# 2010 and leaves the window blank on current macOS, so it is used only as a
# last resort.
cd "$(dirname "$0")"
export TK_SILENCE_DEPRECATION=1

candidates=(/usr/local/bin/python3 /opt/homebrew/bin/python3
            /usr/local/bin/python3.* /opt/homebrew/bin/python3.*
            /Library/Frameworks/Python.framework/Versions/*/bin/python3
            "$HOME"/.pyenv/versions/*/bin/python3 /usr/bin/python3)
fallback=""
for py in "${candidates[@]}"; do
    [ -x "$py" ] || continue
    ver=$("$py" -c "import tkinter; print(tkinter.TkVersion)" 2>/dev/null) || continue
    if [ "$(printf '%s\n' 8.6 "$ver" | sort -V | head -1)" = "8.6" ]; then
        exec "$py" lunasync.pyw
    fi
    [ -z "$fallback" ] && fallback="$py"
done
if [ -n "$fallback" ]; then
    echo "Only Apple's old Tk 8.5 was found; the window may appear blank."
    echo "Fix:  brew install python-tk    (or install Python from python.org)"
    exec "$fallback" lunasync.pyw
fi
echo "No Python with Tkinter was found."
echo "Install one with:  brew install python-tk   or from https://www.python.org/downloads/"
read -r -p "Press Return to close."
