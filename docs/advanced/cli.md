# The CLI

The CLI is accessed by running `ephaptic` in your terminal.

If it doesn't work, you may need to run `.venv/bin/ephaptic` or `~/.local/bin/ephaptic`. Consider adding these to PATH.

::: mkdocs-click
    :module: ephaptic.cli.__main__
    :command: click
    :prog_name: ephaptic generate

!!! note
    You need to pass at least one of `--output` or `--lang`. The default filenames above only kick in when you give a `--lang` without an `--output`.

    `--install-completion` and `--show-completion` go directly on `ephaptic`, not on `ephaptic generate`. So does `ephaptic --version`, which prints the installed version.