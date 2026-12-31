# portablemsvc

**PortableMSVC** is a command-line utility for downloading, extracting, and managing a fully portable Microsoft C/C++ toolchain (MSVC + Windows SDK) on Windows, without requiring a full Visual Studio install.

## Upgrading from 0.3.0

- **VS 2026 Stable is the new default** for `search` and `install`. To keep the
  previous catalog, add `--vs-version 2022` to both commands. In Python, pass
  `vs_version=2022` to `get_available_versions` or `install_msvc`.
- **New lockfiles use v2.** Version 0.4.0 reads v1 and v2. Upgrade every machine
  and build job that reads the lockfile before committing a v2 pin. Existing
  v1 pins still select the same packages. [Lockfile migration](#migrating-a-v1-lockfile)
  is optional.
- If you registered a kit with 0.3.0, run `portablemsvc unregister` before
  replacing or deleting it. Cleanup needs the original kit's `env.json`.

See the [0.4.0 release notes](https://github.com/tgbender/portablemsvc/blob/v0.4.0/releases/0.4.0.md)
for other changes and compatibility notes.

## Features

- Fetch the latest (or specified) MSVC toolset and Windows SDK from the official Visual Studio release channel
- Download and extract ZIPs, VSIX, MSI, and embedded CABs with pure-Python MSI extraction by default
- Preserve `msiexec` extraction as an explicit fallback path
- Prune unneeded files (debug symbols, telemetry, etc.) to minimize disk usage
- Generate `env.json`, `activate.cmd`, `activate.ps1`, and `activate.xsh` for easy environment setup
- Support for xonsh, PowerShell, and Command Prompt activation
- Register/unregister toolchains in **HKCU\Environment**, with automatic PATH backup
- Maintain multiple portable installs side-by-side via a simple JSON database
- Plumbum-based CLI with subcommands for listing, installing, and managing toolchains

## Requirements

- **Windows 10+**
- **Python 3.10+**
- `msiexec.exe` on PATH only when using `PORTABLEMSVC_MSI_EXTRACTOR=msiexec` or `fallback`

Channel and catalog downloads, including cached copies, require a valid Microsoft
signature and authenticated timestamp. Windows checks certificate trust and
revocation. Each chain must end at Microsoft Root Certificate Authority 2010
or 2011. A valid historical timestamp allows an expired signing certificate.
If trust or revocation status cannot be established, acquisition stops.
Existing toolchains and lockfile replay work without fetching a new catalog.

PortableMSVC checks the catalog name, build, type and generation against the
signed channel before caching or using it. A stale build triggers a refresh.
The separate raw catalog SHA-256 mismatch remains a warning after verification.
Individual package downloads still require matching SHA-256 hashes.

## Installation

### Using UV (https://github.com/astral-sh/uv) _Recommended_

```bat
uv tool install portablemsvc
```

The UV tool bin directory may need to be added to PATH.

### Without installing

```bat
uvx portablemsvc --help
uvx portablemsvc search
```

### Using pip

```bat
python -m pip install portablemsvc
```

### Alternative: Clone and install locally

```bat
git clone https://github.com/tgbender/portablemsvc.git
cd portablemsvc
pip install .
```

This provides the `portablemsvc` console script on your PATH.

## Usage

Run `portablemsvc --help` to view global options and subcommands.

## Microsoft License Terms

PortableMSVC is not affiliated with Microsoft. It downloads MSVC and Windows SDK
packages from Microsoft's official Visual Studio release channel, and those
packages remain subject to Microsoft's license terms.

Before installing a toolchain, review the applicable Microsoft terms for your
use case:

- [Visual Studio license terms directory](https://visualstudio.microsoft.com/license-terms/)
- [Visual Studio licensing guidance](https://www.microsoft.com/licensing/guidance/Visual-Studio)
- [Visual Studio redistribution terms](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution)

Passing `--accept-license` means you have reviewed and accept the applicable
Microsoft terms for the packages PortableMSVC downloads and installs. Do not
redistribute downloaded packages, cache contents, or extracted toolchains unless
Microsoft's terms allow it.

### Subcommands

- `search` - Search available MSVC and SDK versions
- `list` - List installed toolchains
- `install` - Install a portable toolchain
- `register` - Register toolchain into HKCU\Environment
- `unregister` - Unregister toolchain from HKCU\Environment
- `install-from-lockfile` - Reproducible install from a lockfile
- `get-path` - Get install path for build scripts
- `get-activate` - Print the activation command for the calling shell

#### Search Available Versions

```bat
portablemsvc search [--vs-version 2022|2026] [--channel release|preview] [--no-cache] [--full]
```

Search for available MSVC and Windows SDK versions before installing.

`search` and `install` default to **VS 2026 Stable**. A plain `install` selects
the released MSVC toolset and latest SDK. Search also lists preview compilers.
Use `--preview-tools` to select the preview compiler or `--channel preview` to
query the Insiders catalog. An explicit `--msvc-version` selects that version.

Use `--vs-version 2022` for the previous default or for older SDKs such as
19041. Installing from a lockfile continues to use its exact packages.

```bat
portablemsvc search --full
portablemsvc install --target x64 --accept-license
portablemsvc install --vs-version 2022 --sdk-version 19041 --accept-license
portablemsvc install --channel preview --preview-tools --target x64 --accept-license
```

The retired VS 2022 Preview catalog is available with
`--vs-version 2022 --channel preview`. Modern SDKs do not supply ARM32 libraries.
Unsupported VS 2026 component/architecture combinations fail before package downloads.

Search checks each version against the default x64 installation plan, with the
other component at its default. Use `--verbose` to see why a version was omitted.

#### Install a Portable Toolchain

```bat
portablemsvc install
  [--vs-version 2022|2026] [--preview-tools]
  [--host x64|x86|arm64]
  [--target x64|x86|arm|arm64|all]
  [--msvc-version <major.minor>]
  [--sdk-version <build>]
  [--channel release|preview]
  [--accept-license]
  [--no-cache]
  [--output <custom_dir>]
```

`--target all` includes ARM32. SDKs without ARM32 libraries reject that request.
Repeat `--target` for the architectures you need, such as `--target x64 --target arm64`.

By default, installs the latest x64 MSVC + SDK under:
`%LOCALAPPDATA%\portable\msvc\msvc-<full_version>_sdk-<build>`

Choose a dedicated directory for `--output`. A nonempty directory can be
replaced only when it has a matching local installation marker or is a
registered legacy kit with local activation metadata. A committed
`portablemsvc.lock` alone never authorizes replacement.

The first requested target selects the primary compiler. Repeating a target
preserves its first position. Installations with different target order or
servicing payloads can coexist under separate default directories.

Before publishing or reusing a kit, PortableMSVC checks required compiler tools,
headers and libraries for every requested target. Finalization removes
`vctip.exe` and `Microsoft.VisualStudio.Telemetry.dll` from the selected compiler bins.

Installation uses one short staging directory next to the destination. PortableMSVC
prepares the compiler, activation scripts and metadata there before replacing an
existing kit. It retains the old kit until the exported lockfile and installation
database are saved, and rolls back on a handled failure. A process interruption
can leave a staging or backup directory for manual recovery.

**Environment Variable Overrides:**

| Variable                     | Purpose                                                                  |
| ---------------------------- | ------------------------------------------------------------------------ |
| `PORTABLEMSVC_CACHE`         | Override download cache directory                                        |
| `PORTABLEMSVC_DATA`          | Override install directory                                               |
| `PORTABLEMSVC_CONFIG`        | Override config directory                                                |
| `PORTABLEMSVC_TEMP`          | Override temp directory                                                  |
| `PORTABLEMSVC_MSI_EXTRACTOR` | Select MSI extractor: `auto`/`pymsi` (default), `msiexec`, or `fallback` |

**Example:**

```bat
set PORTABLEMSVC_CACHE=D:\cache\portablemsvc
portablemsvc install
```

Downloaded package payloads are cached by SHA256 so older toolchain versions can
coexist for lockfile installs. Visual Studio manifests are also retained by
downloaded content hash, with URL metadata pointing at the latest cached body.

#### List Installed Toolchains

```bat
portablemsvc list
```

Displays for each install:

- **ID**
- **Path**
- **MSVC (manifest)** version
- **MSVC (internal)** build folder version
- **SDK** version
- **Host & Targets**
- **Installed at** timestamp

#### Default toolchain selection

Without an explicit selection, `get-path`, `get-activate` and `register` choose
the highest installed MSVC toolset, then the highest primary `cl.exe` file
version recorded in `env.json`. A known compiler version wins over a missing
one. Equal versions, including two unknown versions, favor the newest install.
Automatic selection skips missing or incomplete kits and keeps their records.
An explicit ID fails if its kit is incomplete.

Use `--id` to select a specific installed kit. For reproducible builds,
`get-path --lockfile` and `get-activate --lockfile` match the exact package
hashes, host and ordered targets. A lockfile pins the archive containing
`cl.exe` even when a servicing update keeps the same MSVC package version.

#### Register / Unregister

- Register the toolchain into your user environment:

  ```bat
  portablemsvc register [--id <install_id>]
  ```

- Unregister (restore original PATH):

  ```bat
  portablemsvc unregister [--id <install_id>]
  ```

Registering the same kit again keeps the original environment backup.
Run `portablemsvc unregister` before switching kits or registering a replacement.
New registrations retain their settings for cleanup even if you remove the kit.
For registrations made by 0.3.0, unregister while the original kit is available.

## Example Workflow

1. **Install** the latest x64 toolchain
   (you will be prompted to review and accept the Microsoft license terms):

   ```bat
   portablemsvc install
   ```

2. **Register** it into your environment:

   ```bat
   portablemsvc register
   ```

3. **Activate** the environment in the current shell. Run
   `portablemsvc get-activate` and execute the command it prints. In xonsh,
   use `source` with the returned path. Use `--shell cmd`, `--shell powershell`,
   or `--shell xonsh` to override detection. From the kit directory, you can
   also run the activation script directly.

   **Command Prompt:**

   ```bat
   activate.cmd
   ```

   **PowerShell:**

   ```powershell
   .\activate.ps1
   ```

   **xonsh:**

   ```xonsh
   source activate.xsh
   ```

4. **Verify:**

   ```bat
   where link.exe
   rustup show        # should show x86_64-pc-windows-msvc
   cargo build        # should invoke link.exe from your portable MSVC
   ```

5. **List** all installs:

   ```bat
   portablemsvc list
   ```

6. **Switch** to another install later:

   ```bat
   portablemsvc unregister
   portablemsvc register --id <other_install_id>
   ```

7. **Cleanup**:

   ```bat
   portablemsvc unregister
   ```

## Build Script Integration

The `get-path` command outputs the installation root for use in build scripts:

```powershell
# Get path for the default toolchain
$MSVC_ROOT = portablemsvc get-path

# Get path by lockfile (matches host, ordered targets and artifact hashes)
$MSVC_ROOT = portablemsvc get-path --lockfile .\portablemsvc.lock

# Get path by install ID
$MSVC_ROOT = portablemsvc get-path --id <install_id>

# Use in build
& "$MSVC_ROOT\activate.ps1"
nmake /f Makefile
```

The `env.json` file contains all environment variables needed for building:

- `CC`, `CXX`, `AR` - Compiler paths
- `PATH`, `INCLUDE`, `LIB` - Search paths
- `TOOL_VERSIONS` - PE file versions of tools

## CI/CD Usage

Commit only the generated `portablemsvc.lock` for reproducible builds. It
records the host, ordered targets, tool versions, source manifests, package
URLs and SHA-256 hashes. The installation ID and download paths stay in
`.portablemsvc-install`. Activation paths stay in `env.json` and the local
scripts. Keep the rest of the kit out of version control.

```bat
rem Generate a portable lock, then copy it to the repository root.
portablemsvc install --accept-license --output .\msvc
copy .\msvc\portablemsvc.lock .\portablemsvc.lock

rem In CI, install the pinned packages.
portablemsvc install-from-lockfile portablemsvc.lock --accept-license
```

Only use lockfiles from repositories and commits you trust. They specify the
exact URLs and hashes of the tools you will run.

### Migrating a v1 lockfile

Keep the v1 lock until every consumer runs PortableMSVC 0.4.0 or later.
To remove machine-specific paths without changing the pinned packages,
replay the v1 lock into a fresh directory with 0.4.0. The command leaves
the input file intact and writes a v2 lock inside the new kit.

```powershell
portablemsvc install-from-lockfile .\portablemsvc.lock --output .\msvc-v2
portablemsvc get-path --lockfile .\msvc-v2\portablemsvc.lock
```

After verifying your build, copy `msvc-v2\portablemsvc.lock` over the
repository's `portablemsvc.lock` and commit that file alone.

Some 0.3.0 locks for SDK 26100 omit the SDK installers. If replay reports
missing SDK headers or libraries, generate a fresh lock from the catalog.
This example requests MSVC 14.44 with SDK 26100. Adjust the toolset, host
and targets to match your project.

```bat
portablemsvc install --vs-version 2022 --msvc-version 14.44 --sdk-version 26100 --output .\msvc-rebuilt
```

The catalog may now contain a newer compiler build. Verify the rebuilt kit
before replacing your original pin.

### GitHub Actions example

```yaml
- uses: actions/setup-python@v5
  with:
    python-version: "3.12"
- uses: astral-sh/setup-uv@v5
- run: uv tool install portablemsvc==0.4.0
- run: portablemsvc install-from-lockfile portablemsvc.lock --accept-license
  env:
    PORTABLEMSVC_CACHE: D:\cache\portablemsvc
# Get the path and use it
- run: |
    $msvcPath = portablemsvc get-path --lockfile portablemsvc.lock
    & "$msvcPath\activate.ps1"
    cargo build --release
  shell: pwsh
```

## Contributing

Contributions and issues are welcome!

- Run `mise run lint` to check code style and types
- Run `mise run test` to run the test suite
- Run `mise run test-most` before changing installer behavior
- Keep PRs focused on a single feature or bugfix
- Add tests for all new behavior

## Publishing

Releases are published from the manual GitHub Actions `release` workflow on the `main` branch.
The publish job uses PyPI trusted publishing through the `pypi` environment, which requires reviewer approval and a 60 second wait timer before upload.

## License

This project is MIT-licensed. See [LICENSE](LICENSE) for details.

## Disclaimer

PortableMSVC is provided as-is. You are responsible for complying with the
licenses for any Microsoft packages you download, install, use, or redistribute.

## Acknowledgments

Huge thanks to [@mmozeiko](https://github.com/mmozeiko) for foundational work on portable MSVC tooling inspiration.

## Testing 🔍

Run the test suite:

```bash
# Fast tests, including catalog and small download checks
mise run test

# Most tests including slow_installs but not integration (~20GB downloads)
mise run test-most

# Full suite including integration and live certificate checks (~20GB downloads)
mise run test-all
```

Test coverage includes:

- C/C++ compilation with Windows SDK headers
- Static library creation with `lib.exe`
- Tool version capture (PE file metadata)
- Environment variable verification
- Lockfile-based reproducible installs
