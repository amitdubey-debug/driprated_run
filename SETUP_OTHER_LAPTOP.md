# Run from another laptop in VS Code

The source, page configuration, scripts and tests are in:
`https://github.com/amitdubey-debug/driprated_run.git`.

Use Python 3.12 for the environment tested on the development laptop; Python
3.10 or newer is required by the source. Install Git, VS Code, the VS Code Python
extension, and current Google Chrome. The runner uses `BROWSER_CHANNEL=chrome`
and enforces `MINIMUM_CHROME_MAJOR` from `.env`; bundled Chromium is not used as
an automatic replacement for the selected Chrome channel.

## Files to transfer separately

The repository includes current `.env` runtime settings with API credentials blank.
Copy `residential_proxies.txt` privately into the cloned repository's root folder.
If needed, supply `CAPSOLVER_API_KEY` through the process environment rather than
committing it to the public repository. Export it before launching Python on macOS
or Linux, or set `$env:CAPSOLVER_API_KEY` in the same PowerShell session on Windows.

Do not add proxy credentials or API keys to tracked files. If `.env` contains
absolute paths from the old laptop, adjust them for the new laptop.

`proxies.txt` is only additionally required when your `.env` selects
`PROXY_MODE=list` for the general session proxy manager. The affiliate task reads
`residential_proxies.txt` separately, including when `PROXY_MODE=none`.

Optional: copy `data/proxy_warmups/` to preserve one-time warm-up markers. Existing
reports and logs can be copied if you want their history, but they are not needed
to start. Do not copy `.venv/`, `venv/`, `__pycache__/` or browser profile folders
between laptops; create the environment locally. Runtime directories are created
by the runner.

## Windows: PowerShell / VS Code terminal

```powershell
git clone https://github.com/amitdubey-debug/driprated_run.git
cd driprated_run
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
code .
```

In VS Code, run **Python: Select Interpreter** and choose
`.venv\Scripts\python.exe`. Using the full Python path above avoids PowerShell
activation-policy issues. Alternatively, `setup_windows.bat` creates a `venv`
folder; select `venv\Scripts\python.exe` when using that setup method.

Copy the private proxy file into the root before running:

```powershell
.\.venv\Scripts\python.exe main.py --help
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
.\.venv\Scripts\python.exe main.py --loop --pages gardenit,gardenfr,kitchen,beautyuk,beautyge,pharmicauk,aliexpressuk,furniture
```

The tests are offline. The final command starts the configured live runner.
`requirements.lock.txt` pins the tested direct packages; pip selects appropriate
Windows dependencies. `tzdata` supplies the timezone database used by diagnostic
scripts on Windows. This release's Windows setup has not been tested on a Windows
machine; the development environment is macOS with Python 3.12.

## macOS / Linux: terminal

```bash
git clone https://github.com/amitdubey-debug/driprated_run.git
cd driprated_run
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.lock.txt
code .
```

Select `.venv/bin/python` in VS Code, copy the private proxy file into the root, then:

```bash
.venv/bin/python main.py --help
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python main.py --loop --pages gardenit,gardenfr,kitchen,beautyuk,beautyge,pharmicauk,aliexpressuk,furniture
```

A graphical desktop is required for manual verification. Native desktop focus and
sound notifications are implemented for macOS. Other platforms use Chrome window
restore/tab focus, without the macOS notification helper.

## Settings and results

The shared `.env` includes the current concurrency, batch intervals and manual
verification wait settings. Review concurrency against the new laptop's capacity before
starting. Avoid accidentally starting a second live runner on the original laptop
if you intend to move the run rather than run both.

Use Ctrl+C and allow cleanup/report writing to finish. New reports are created in
`data/reports/`, including validation evidence JSON for auditing merchant outcomes.
Browser confirmation is separate from affiliate-network acceptance or credit.

For later code updates, stop the runner, run `git pull`, update packages with
`requirements.lock.txt` when needed, then restart. Proxy credentials remain local; keep API keys out of tracked files.
