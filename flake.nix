{
  description = "Millhand — Python 3.12 dev shell (NixOS)";

  # A NixOS release branch rather than nixpkgs-unstable: this shell only wants
  # a stable python312, and matching the branch the host already tracks means
  # the store paths are shared rather than duplicated.
  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-26.05";

  outputs =
    { nixpkgs, ... }:
    let
      # Linux only. The LD_LIBRARY_PATH fix below is a glibc-loader concern;
      # macOS users run setup.sh against a normal python3.12 and need none of
      # this.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      # The triage UI as a runnable package, for hosting it as a service rather
      # than launching run-ui.sh by hand.
      #
      # This can be a plain `withPackages` where the dev shell cannot, and the
      # reason is the whole point: the UI imports NONE of the scraping stack.
      # No jobspy, so no numpy==1.26.3, so no python312 pin and no wheel-loader
      # LD_LIBRARY_PATH problem — every dependency it does have is in nixpkgs.
      # No test holds that claim: the suite's venv carries the whole pipeline,
      # so a scraping import added to the UI path stays green there and breaks
      # only here, at startup. What holds it today is the UI deferring its
      # heavy imports into the routes that use them; tests/test_ui_package_deps.py
      # holds only that this list matches requirements-ui.txt.
      #
      # It deliberately does NOT wrap run-ui.sh: that script pip-installs into
      # a .venv and is for a developer on a laptop. A service wants an argv it
      # can put in ExecStart, with the environment supplied by systemd.
      #
      #   nix run .#ui -- --host 127.0.0.1 --port 8801
      #
      # It takes uvicorn's argv and nothing else; the three environment
      # variables a hosted instance needs are the service's to set, and
      # run-ui.sh is where they are otherwise implied:
      #   UI_LAN=1          REQUIRED for any instance a person reaches over a
      #                     network. It accepts the browser's cross-origin POST
      #                     from the vhost AND is what turns the password check
      #                     on at all — omit it and every GET (`/api/jobs`,
      #                     `/api/reports/{n}`: the whole tracker and every
      #                     evaluation report) is served unauthenticated to
      #                     anyone who reaches the proxy.
      #   NOT UI_TRUST_LOOPBACK_PEER — a hosted instance behind a proxy must
      #                     leave it unset. The proxy is the TCP peer, so
      #                     setting it would hand the loopback-only routes
      #                     (reset, runs, the route that writes repository
      #                     secrets) to anyone with the password.
      #   UI_PASSWORD=...   required — the module refuses to import without it
      #   UI_ALLOWED_HOSTS  the vhost name the browser will send as Host/Origin;
      #                     unset, the server works out this machine's own
      #                     names, which will not include it
      #   UI_REMOTE_OWNER   optional: the board owner's GitHub login. A request
      #                     whose X-Millhand-Login header (the proxy's to set,
      #                     after sign-in) names it may use the owner routes
      #                     beyond the LAN three — evaluating a job by link,
      #                     first. The server refuses to start with it unless
      #                     UI_LAN is set, or beside UI_TRUST_LOOPBACK_PEER;
      #                     .env cannot set it.
      #   CAREER_OPS_PATH   optional; defaults to ./career-ops under the cwd
      #
      # Behind a reverse proxy on the SAME host, pass
      # `--forwarded-allow-ips 127.0.0.1` (uvicorn's default, stated
      # explicitly) and have the proxy send X-Forwarded-For — nginx's
      # `recommendedProxySettings = true` does — so the server sees each real
      # client rather than the proxy. Without it every request looks like
      # loopback, which is why UI_TRUST_LOOPBACK_PEER stays unset above: with
      # it set, that would open `server.py`'s loopback-only routes to anyone
      # who can reach the proxy.
      #
      # `board` is the same server with what its AI features need on the
      # machine — evaluating a job by link, a tailored résumé and cover letter,
      # reading an uploaded résumé — plus `millhand-hosted` to provision and
      # check a checkout. A homelab takes it as a flake input and runs each
      # person's board from it, so the list lives here, guarded, rather than in
      # a copy on the host that drifts from this one. It sits BESIDE `ui`
      # rather than replacing it: its closure is ~3.3 GB to the ui's ~0.45 GB,
      # LibreOffice most of it, which a triage-only deployment has no use for.
      # Same argv and environment variables as above, plus the provider key
      # the AI features spend (GEMINI_API_KEY, …), from the service or the
      # checkout's .env.
      #
      #   nix run .#board -- --host 127.0.0.1 --port 8801
      #
      # `form-filler` is pipeline/form_runner.py alone, for a server that runs it
      # as a user of its own, away from the boards and their keys: one job on
      # stdin, what happened on stdout, nothing on its command line. Unlike the
      # others it runs the code in this flake and not a checkout's, so it moves
      # only when the flake input is bumped. Both systems here have its browser.
      packages = forAllSystems (
        pkgs:
        let
          # One name per line of requirements-ui.txt — including the extra,
          # which nixpkgs already ships as data. Listing its six members by
          # hand (httptools, uvloop, websockets, watchfiles, python-dotenv,
          # pyyaml) was a second statement of `uvicorn[standard]` that froze
          # today's answer and made each look like an independent decision.
          # tests/test_ui_package_deps.py holds this list to that file.
          uiPythonDeps =
            ps:
            (with ps; [
              fastapi
              uvicorn
              markdown
              python-multipart
            ])
            ++ ps.uvicorn.optional-dependencies.standard;
          py = pkgs.python3.withPackages uiPythonDeps;
          ui =
            pkgs.writeShellApplication {
              name = "millhand-ui";
              runtimeInputs = [
                py
                pkgs.gh
                pkgs.git
              ];
              # gh: the Refresh and Push routes shell out to it. git: the
              # self-update route. Neither is optional for a hosted instance.
              # `python -m`, not a bare `uvicorn`: it puts the working directory
              # on sys.path, which is what makes pipeline.app.server importable
              # from the checkout a service sets as its WorkingDirectory.
              text = ''
                exec python -m uvicorn pipeline.app.server:app "$@"
              '';
            };

          # One name per line of requirements-board.txt, ADDED to the ui list
          # rather than restating it, so a UI dependency reaches the board
          # with no second edit. Still no scraping stack (a board never
          # scrapes), which is why pkgs.python3 serves here as it does for
          # `ui`. pyyaml and python-dotenv also arrive with uvicorn's extra;
          # they are listed because the board's own code imports them, and an
          # extra is uvicorn's to change. tests/test_board_package_deps.py
          # holds this list to that file. urllib3 arrives with requests too; it
          # is named because pipeline/net_guard.py imports it itself
          # (requirements-board.txt pins a floor for pip; here it is the pinned
          # nixpkgs' version, 2.6.3 when this was written).
          boardPythonDeps =
            ps: with ps; [
              requests
              urllib3
              pyyaml
              python-dotenv
              anthropic
              google-genai
              openai
              python-docx
              pdfplumber
              odfpy
            ];
          boardPy = pkgs.python3.withPackages (ps: uiPythonDeps ps ++ boardPythonDeps ps);

          # nixpkgs' LibreOffice carries no fonts at run time (its font set is
          # in its BUILD environment only) and a server has none, while
          # resume_render asks for Arial and the one-page fit measures the PDF
          # LibreOffice makes: a substitute with other metrics moves every line
          # break, and with them the page count. Liberation Sans is metric-
          # compatible with Arial; Carlito and Caladea are the same for Calibri
          # and Cambria, the python-docx template's theme fonts, which the base
          # PDF of a Markdown résumé uses (resume_markdown names no font).
          #
          # The alias itself is fontconfig's stock 30-metric-aliases.conf, and
          # makeFontsConf does not carry it: it drops every <include> of the
          # stock fonts.conf and adds only `includes`, by default the host's
          # /etc/fonts/conf.d — which a headless host may not have, and which
          # would make the fit depend on the host. So include fontconfig's own
          # conf.d instead.
          fontsConf = pkgs.makeFontsConf {
            fontDirectories = [
              pkgs.liberation_ttf
              pkgs.carlito
              pkgs.caladea
            ];
            includes = [ "${pkgs.fontconfig.out}/etc/fonts/conf.d" ];
          };

          # Both programs get the same PATH and environment, so the npm that
          # `millhand-hosted provision` runs in career-ops (which is why this
          # must be a nodejs that ships npm) belongs to the node the server
          # then runs career-ops' merge-tracker.mjs on, after every
          # evaluation. nodejs_24 is the dev shell's choice, which is where
          # that npm side is tested. gh and git as for `ui`; soffice renders
          # the résumé PDF. FONTCONFIG_FILE only when unset, so a host's own
          # font setup — a real Arial, say — wins.
          boardProgram =
            name: argv:
            pkgs.writeShellApplication {
              inherit name;
              runtimeInputs = [
                boardPy
                pkgs.gh
                pkgs.git
                pkgs.nodejs_24
                pkgs.libreoffice
              ];
              text = ''
                export FONTCONFIG_FILE="''${FONTCONFIG_FILE:-${fontsConf}}"
                exec python -m ${argv} "$@"
              '';
            };
          board = pkgs.symlinkJoin {
            name = "millhand-board";
            paths = [
              (boardProgram "millhand-board" "uvicorn pipeline.app.server:app")
              (boardProgram "millhand-hosted" "pipeline.hosted")
              (boardProgram "millhand-packets" "pipeline.packets")
            ];
            meta.mainProgram = "millhand-board";
          };

          # What pipeline/form_runner.py imports, and the script it puts in the
          # page. A module missing here would stop the server's form filler and
          # nothing else, so tests/test_form_filler_package.py follows its imports.
          formSource = pkgs.lib.fileset.toSource {
            root = ./.;
            fileset = pkgs.lib.fileset.unions [
              ./pipeline/__init__.py
              ./pipeline/agent_cli.py
              ./pipeline/form_fill.js
              ./pipeline/form_runner.py
              ./pipeline/stdio.py
            ];
          };

          # One name per line of requirements-forms.txt; the same test holds it.
          formPythonDeps = ps: with ps; [ playwright ];
          formPy = pkgs.python3.withPackages formPythonDeps;

          # The picture of a filled-in form is what the person says yes to, so a
          # name in any script has to show in it, and a server has no fonts.
          # `includes` as for the board's; nothing is looked for in a home or in
          # /usr/share, so the picture is the same wherever this runs.
          formFonts = pkgs.makeFontsConf {
            fontDirectories = [
              pkgs.liberation_ttf
              pkgs.noto-fonts
              pkgs.noto-fonts-cjk-sans
              pkgs.noto-fonts-color-emoji
            ];
            impureFontDirectories = [ ];
            includes = [ "${pkgs.fontconfig.out}/etc/fonts/conf.d" ];
          };

          # The form filler's Python, with nothing of the caller's environment:
          # no key can be in there to leak, and no variable of theirs picks the
          # browser, the fonts or the code. -P keeps the working directory off
          # sys.path, where `python -m` would put it first. A program of its own
          # (`form-filler.python`) so that a test can start form_runner.main at a
          # made-up employer with everything else as the server has it.
          formPython = pkgs.writeShellApplication {
            name = "millhand-form-python";
            text = ''
              exec ${pkgs.coreutils}/bin/env -i \
                LANG=C.UTF-8 \
                PYTHONPATH=${formSource} \
                PLAYWRIGHT_CHROMIUM_PATH=${pkgs.chromium}/bin/chromium \
                FONTCONFIG_FILE=${formFonts} \
                ${formPy}/bin/python -P -s "$@"
            '';
          };
          formFiller = pkgs.writeShellApplication {
            name = "millhand-form-filler";
            text = ''
              exec ${pkgs.lib.getExe formPython} -m pipeline.form_runner
            '';
            passthru.python = formPython;
          };
        in
        {
          inherit ui board;
          default = ui;
          form-filler = formFiller;
        }
      );

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          # python312, not pkgs.python3 (3.13 on this branch): python-jobspy
          # still pins numpy==1.26.3, which publishes no cp313 wheel. Same
          # constraint setup.sh calls out.
          #
          # Not python312.withPackages: yake has no nixpkgs attribute, so the
          # dependency set cannot be expressed in Nix without packaging it by
          # hand. (google-genai, once missing too, is there now; the board
          # package above uses it.) requirements.txt stays the source of truth,
          # and setup.sh / run.sh / run-ui.sh work verbatim inside this shell.
          packages = with pkgs; [
            python312
            nodejs_24 # setup-profile.mjs, career-ops npm deps
            gh # the Setup wizard pushes GitHub secrets
            git

            # bashInteractive, not the default bash: career-ops'
            # batch-runner.sh verifies a worker actually wrote its report with
            # `compgen -G`, and pkgs.bash is built --disable-progcomp, so
            # compgen is not a builtin there. It exits 127 "command not found",
            # the `[[ -z "$(compgen -G ...)" ]]` guard reads that as an empty
            # glob, and every SUCCESSFUL evaluation is recorded
            # "❌ Failed (no report file on disk)" — then retried MAX_RETRIES
            # times, tripling the spend for a result already on disk. A guard
            # written to fail closed was failing closed on completed work.
            bashInteractive

            # The agent CLIs pipeline/agent_cli.py launches — the browser agent
            # that applies for you, and `--batch`. Two of the three free entries
            # are packaged; the third is not, and that is worth writing down
            # because the obvious guess is wrong.
            #
            # Both of these LAG the versions the registry's flags were read off
            # (opencode 1.15.10 here vs 1.18.30 there; gemini-cli 0.42.0 vs
            # 0.59.0). Same major on both, so the interactive argv and the model
            # flag hold — but a pinned nixpkgs is the point, and if you need a
            # newer one, `npm install -g @google/gemini-cli` works inside this
            # shell because the shellHook sets NPM_CONFIG_PREFIX (npm's default
            # global prefix is inside the read-only store).
            #
            # gemini-cli's mainProgram is `gemini`, which is the `binary` the
            # registry names — not `gemini-cli`, so it resolves as written.
            opencode
            gemini-cli

            # `agy` is deliberately absent. `pkgs.antigravity` is NOT it: that
            # is buildVscode with executableName = "antigravity", the
            # Antigravity IDE (a VS Code fork). The `agy` CLI ships as a
            # prebuilt dynamically-linked binary from antigravity.google, which
            # will not start here without programs.nix-ld or an
            # autoPatchelfHook derivation — and note that the LD_LIBRARY_PATH
            # block below does not help with that: nix-ld is for foreign
            # EXECUTABLES, that block is for Python wheels dlopening bare
            # sonames. Its registry entry also carries no verified_against, and
            # its free tier is a small WEEKLY quota, so it is the last of the
            # three worth the effort rather than the first.

            # soffice, for --handoff-tailor's one-page resume fit and the
            # LibreOffice-gated tests in tests/test_resume_build.py. A ~2 GB
            # closure, and the stage degrades gracefully without it — but
            # --handoff-tailor is the résumé half of the apply path, so it is
            # in by default now. Drop this line if your system profile already
            # provides soffice, or if you never use that flag.
            libreoffice
          ];

          # Libraries the pip-installed manylinux wheels load at import time.
          #
          # A wheel's .so records its dependencies as bare sonames (libz.so.1),
          # which the loader resolves through the default search path — and on
          # NixOS there is no /usr/lib holding them. numpy is the one that bites
          # first, and it reports the miss as the thoroughly misleading "you
          # should not try to import numpy from its source directory"; the real
          # error is visible via
          #   ldd .venv/lib/python3.12/site-packages/numpy/core/_multiarray_umath*.so
          #
          # programs.nix-ld does NOT cover this. nix-ld replaces the
          # /lib64/ld-linux stub so foreign *executables* start, but python here
          # is a Nix build using the Nix loader, and nothing consults
          # NIX_LD_LIBRARY_PATH when it dlopens an extension module.
          LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath (
            with pkgs;
            [
              stdenv.cc.cc.lib # libstdc++.so.6 / libgcc_s — pandas, pydantic-core, tls-client
              zlib # libz.so.1 — numpy, pillow, lxml
              libxml2 # lxml, when its wheel does not vendor them
              libxslt
              openssl # cryptography, via pdfminer.six
            ]
          );

          # career-ops calls chromium.launch() with no executablePath, so it
          # takes whatever these point at. The chromium `npx playwright install`
          # downloads is a generic-linux build that will not start here, so skip
          # that download and hand it the nixpkgs browsers instead.
          #
          # The browsers are keyed to a driver version, and career-ops asks for
          # "playwright": "^1.58.1" with no committed lockfile — so a plain npm
          # install floats past whatever nixpkgs ships and chromium then
          # refuses to launch. setup.sh reconciles the two: BROWSERS_PATH is
          # its signal that the browsers are managed outside npm, and
          # DRIVER_VERSION is what it pins the npm side to. Both move together
          # on a nixpkgs bump, so there is nothing to re-pin by hand.
          PLAYWRIGHT_BROWSERS_PATH = "${pkgs.playwright-driver.browsers}";
          PLAYWRIGHT_DRIVER_VERSION = pkgs.playwright-driver.version;
          PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD = "1";
          PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "true";
          # The Python Playwright (requirements-forms.txt) brings a node of its own
          # that will not start here either.
          PLAYWRIGHT_NODEJS_PATH = "${pkgs.nodejs_24}/bin/node";

          shellHook = ''
            # npm's default global prefix is inside the read-only store, so
            # `npm install -g` fails here. Pointing it at the user's home is
            # what makes a NEWER agent CLI than the one nixpkgs pins
            # installable from inside this shell.
            export NPM_CONFIG_PREFIX="''${NPM_CONFIG_PREFIX:-$HOME/.npm-global}"
            export PATH="$NPM_CONFIG_PREFIX/bin:$PATH"

            # Put an existing venv first, so `python` and `pytest` mean the
            # project's — whichever subdirectory the shell was entered from.
            root=$(git rev-parse --show-toplevel 2>/dev/null || echo "$PWD")
            if [ -x "$root/.venv/bin/python" ]; then
              export VIRTUAL_ENV="$root/.venv"
              export PATH="$root/.venv/bin:$PATH"
              echo "Millhand — $(python --version 2>&1) (.venv)"
            else
              echo "Millhand — no .venv yet, run ./setup.sh"
            fi
          '';
        };
      });
    };
}
