"""protect-read.sh keeps agents out of the paths in ~/.claude/agent-deny-paths.

The list is private (not in git) and optional, so it cannot feed settings.json `Read(...)`
rules and the hook is the only layer: it must stop direct reads, and recursive walks from
a parent (`grep -r TOKEN proj` printed a file Claude Code's own rule denied, 2026-11-16).
These run the deployed hook against a fake $HOME.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CLAUDE = Path(__file__).resolve().parents[2]
HOOKS = CLAUDE / "hooks"


class ProtectReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(os.path.realpath(self.temp.name)) / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        (self.home / ".claude/hooks").symlink_to(HOOKS)
        self.repo = self.home / "dev/proj"
        (self.repo / "vault/a").mkdir(parents=True)
        (self.repo / "vault/a/caption.txt").write_text("SECRET\n")
        (self.repo / "src").mkdir()
        (self.repo / "src/run.py").write_text("print(1)\n")
        self.deny_list = self.home / ".claude/agent-deny-paths"
        self.deny_list.write_text("# private list\n\n~/dev/proj/vault\n")
        self.env = {**os.environ, "HOME": str(self.home)}

    def run_hook(self, tool, tool_input, cwd=None, hooks=None):
        payload = {"session_id": "s", "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.repo)}
        result = subprocess.run(["bash", str((hooks or self.home / ".claude/hooks") / "protect-read.sh")],
                                input=json.dumps(payload), text=True, capture_output=True, env=self.env, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        out = json.loads(result.stdout or "{}")
        self.assertNotIn("permissionDecision", out)
        return out.get("hookSpecificOutput", {}).get("permissionDecision", "allow")

    def bash(self, command, cwd=None):
        return self.run_hook("Bash", {"command": command}, cwd)

    def test_list_is_private_and_optional(self):
        self.assertFalse((HOOKS / "agent-deny-paths").exists())
        read = ("Read", {"file_path": str(self.repo / "vault/a/caption.txt")})
        self.assertEqual(self.run_hook(*read), "deny")
        for content in (None, "", "# only comments\n\n", "relative/path\n", "\xff\xfe garbage\n"):
            if content is None:
                self.deny_list.unlink()
            else:
                self.deny_list.write_text(content, errors="surrogateescape")
            self.assertEqual(self.run_hook(*read), "allow", content)
            self.assertEqual(self.run_hook("Bash", {"command": "grep -r SECRET ."}), "allow", content)
        self.deny_list.write_text("relative/path\n~/dev/proj/vault\n")
        self.assertEqual(self.run_hook(*read), "deny")

    def test_hook_is_registered_for_reading_tools(self):
        hooks = json.loads((CLAUDE / "settings.json").read_text())["hooks"]["PreToolUse"]
        matchers = [h["matcher"] for h in hooks if any("protect-read.sh" in c["command"] for c in h["hooks"])]
        self.assertEqual(len(matchers), 1)
        for tool in ("Bash", "Read", "Glob", "Grep", "Edit", "Write"):
            self.assertIn(tool, matchers[0].split("|"))

    def test_direct_references_are_denied(self):
        for command in ("cat vault/a/caption.txt", "ls vault", "ls ./vault/", "cat ~/dev/proj/vault/x",
                        'cat "$HOME/dev/proj/vault/a/caption.txt"', "cd vault && cat a/caption.txt",
                        "cd ~/dev/proj && ls vault", "head vau*/a/*", "cat src/../vault/a",
                        "python3 -c \"print(open('vault/a/caption.txt').read())\"",
                        "bash -c 'ls -la vault'", "python3 -c \"open('vault/a/caption.txt'); print('!')\"", "rg --files --glob=x vault", "git -C ~/dev/proj/vault log",
                        "cp -t /tmp vault/a/caption.txt", "tar --file=vault/a.tar -x", "ls ~/dev/*/vault"):
            self.assertEqual(self.bash(command), "deny", command)
        self.assertEqual(self.bash("ls proj/vault", cwd=self.home / "dev"), "deny")

    def test_words_with_two_leading_slashes(self):
        for command in ("jq '.a // empty' x.json", "git worktree list | sed -n 's/^worktree //p'",
                        "python3 -c 'print(7 //2)'"):
            self.assertEqual(self.bash(command), "allow", command)
        self.assertEqual(self.bash(f"cat /{self.repo}/vault/a/caption.txt"), "deny")

    def test_recursive_walks_above_the_path_are_denied_unless_they_exclude_it(self):
        for command in ("grep -r SECRET .", "grep -rn SECRET", "rg SECRET", "rg SECRET ~/dev", "find . -name '*.txt'",
                        "ls -R", "tree", "tar czf /tmp/x.tgz .", "cp -r . /tmp/copy", "du -a ~/dev", "ls ~/dev/**/*.txt",
                        "fd txt", "rsync -a ./ /tmp/x", "zip -r /tmp/x.zip ."):
            self.assertEqual(self.bash(command), "deny", command)
        for command in ("rg SECRET -g '!vault'", "rg SECRET --glob '!vault/**'", "grep -r --exclude-dir=vault SECRET .",
                        "grep -r SECRET --exclude-dir vault .", "find . -path '*/vault' -prune -o -name '*.py' -print",
                        "fd -E vault py", "tar --exclude=vault -czf /tmp/x.tgz .", "rg SECRET -g '*.py' -g '!vault'",
                        "rsync -a --exclude=vault/ ./ /tmp/x", "find -L . -name vault -prune -o -print", "tree -I 'node_modules|vault'"):
            self.assertEqual(self.bash(command), "allow", command)
        # Exclusions that still walk into the directory (cross-review C1).
        for command in ("grep -r --exclude=vault SECRET .", "rg SECRET -g '!vault-backup'", "rg SECRET -g vault",
                        "find . -not -name vault -type f -print", "find . -name vault -print",
                        "fd -E vault-old txt",
                        # cross-review round 2: patterns the command never matches, and later overrides
                        "grep -r --exclude-dir='vault/**' SECRET .", "find . -path vault -prune -o -type f -print",
                        "rg SECRET -g '!vault' -g '*'", "rsync -a --include='vault/**' --exclude=vault ./ /tmp/x",
                        # round 3: prune that never runs, children-first walks, wildcard semantics
                        "find . -depth -name vault -prune -o -type f -print",
                        "find . -false -name vault -prune -o -type f -print",
                        "tar -cf /tmp/out.tar --no-wildcards --exclude=peo?le .", "grep -r --exclude-dir='vau*' SECRET .",
                        "tar --anchored --exclude=vault -cf /tmp/o.tar .",
                        # round 4: -path patterns that miss ./vault, attached rsync filter rules
                        "find . -path '*x/vault' -prune -o -type f -print", "rsync -a '-f+ *' --exclude=vault ./ /tmp/x",
                        "rsync -avf '+ *' --exclude=vault ./ /tmp/x"):
            self.assertEqual(self.bash(command), "deny", command)

    def policy(self, entries, payload):
        deny_list = self.home / "list"
        deny_list.write_text("\n".join(entries) + "\n")
        result = subprocess.run(["python3", str(HOOKS / "_read_policy.py"), str(deny_list), str(self.home)],
                                input=json.dumps(payload), text=True, capture_output=True, check=True)
        return result.stdout.split()[0]

    def test_glob_entries_are_reached_by_walks_from_their_prefix(self):
        (self.home / "w/a/vault").mkdir(parents=True)
        for cwd in ("w", "w/a", "w/a/vault"):
            payload = {"tool_name": "Bash", "tool_input": {"command": "rg SECRET"}, "cwd": str(self.home / cwd)}
            self.assertEqual(self.policy(["~/w/*/vault"], payload), "deny", cwd)
        payload = {"tool_name": "Bash", "tool_input": {"command": "rg SECRET"}, "cwd": str(self.home / "w/a")}
        self.assertEqual(self.policy(["~/w/b*/vault"], payload), "allow")
        self.assertEqual(self.policy(["~/**/.secrets"], payload), "deny")
        payload["tool_input"]["command"] = "cat x/.secrets/k"
        self.assertEqual(self.policy(["~/**/.secrets"], payload), "deny")
        # `**` matches zero directories too (cross-review: /tmp/**/.secrets missed /tmp/.secrets/key).
        read = {"tool_name": "Read", "tool_input": {"file_path": str(self.home / ".secrets/key")}, "cwd": str(self.home)}
        self.assertEqual(self.policy(["~/**/.secrets"], read), "deny")
        self.assertEqual(self.policy(["~/w/**"], {**read, "tool_input": {"file_path": str(self.home / "w")}}), "deny")
        # A glob in the last segment has no exclusion that provably covers it.
        (self.home / "w/vault2").mkdir()
        payload = {"tool_name": "Bash", "tool_input": {"command": "rg SECRET --glob=!vault"}, "cwd": str(self.home / "w")}
        self.assertEqual(self.policy(["~/w/vault*"], payload), "deny")
        payload["tool_input"]["command"] = "rg SECRET -g '!.secrets'"
        self.assertEqual(self.policy(["~/**/.secrets"], payload), "allow")

    def test_directory_only_exclusions_do_not_cover_files(self):
        (self.home / "w/a").mkdir(parents=True)
        (self.home / "w/a/caption.txt").write_text("SECRET\n")
        walk = {"tool_name": "Bash", "cwd": str(self.home / "w")}
        for entry in ("~/w/*/caption.txt", "~/w/a/caption.txt"):
            for command in ("grep -r --exclude-dir=caption.txt SECRET .", "ag --ignore-dir caption.txt SECRET"):
                self.assertEqual(self.policy([entry], {**walk, "tool_input": {"command": command}}), "deny", (entry, command))
            for command in ("rg SECRET -g '!caption.txt'", "find . -name caption.txt -prune -o -print"):
                self.assertEqual(self.policy([entry], {**walk, "tool_input": {"command": command}}), "allow", (entry, command))
        for levels, verdict in ((1, "allow"), (2, "deny")):  # a file at the last level is read, a folder is only named
            command = {"command": f"rg SECRET --max-depth {levels}"}
            self.assertEqual(self.policy(["~/w/a/caption.txt"], {**walk, "tool_input": command}), verdict, levels)

    def test_newline_starts_a_new_command(self):
        self.assertEqual(self.bash("true\nrg SECRET"), "deny")
        self.assertEqual(self.bash("cd src\nrg SECRET"), "allow")
        self.assertEqual(self.bash("cd missing\nrg SECRET"), "deny")  # the cd fails, so the walk starts here
        self.assertEqual(self.bash("python3 -c 'a = 1\nprint(a)'"), "allow")

    def test_backticks_are_command_substitution(self):
        self.assertEqual(self.bash("echo `cat ./*/a/caption.txt`"), "deny")
        self.assertEqual(self.bash("echo `rg SECRET`"), "deny")
        self.assertEqual(self.bash("echo `date`"), "allow")
        # A closing backtick or parenthesis glued to a separator still ends the command.
        self.assertEqual(self.bash("echo `date`; grep -r SECRET ."), "deny")
        self.assertEqual(self.bash("(echo hi); grep -r SECRET ."), "deny")

    def test_globs_inside_quoted_text_are_not_expanded(self):
        self.assertEqual(self.bash("python3 -c \"print('/**')\"", cwd=self.home / "dotfiles"), "allow")

    def test_heredoc_bodies_are_not_globs_unless_a_shell_may_run_them(self):
        js = "/**\n * Doc comment.\n */\nexport const a = 1;"
        for cwd in (self.home / "dotfiles", self.repo):  # the repo holds the denied dir
            for opener in ("cat > out.ts <<'EOF'", "cat > out.ts << EOF", "cat > out.ts <<-EOF", "tee out.ts <<\"EOF\""):
                self.assertEqual(self.bash(f"{opener}\n{js}\nEOF\necho done", cwd=cwd), "allow", (cwd, opener))
        # A literal path in the body still counts.
        self.assertEqual(self.bash(f"python3 - <<'PY'\nopen('{self.repo}/vault/a/caption.txt')\nPY"), "deny")
        # Commands in a body still count: fed to a shell, through $(...), or piped on.
        for command in ("bash <<'EOF'\nrg SECRET\nEOF", "cat <<EOF\n$(rg SECRET)\nEOF",
                        "cat <<'EOF' | bash\nrg SECRET\nEOF", "cd ..; bash <<'EOF'\ngrep -r SECRET proj\nEOF"):
            self.assertEqual(self.bash(command), "deny", command)
        # A body run by a shell, or a command substitution in an unquoted body, keeps its globs.
        self.assertEqual(self.bash("cat <<EOF\n$(cat ./*/a/caption.txt)\nEOF"), "deny")
        self.assertEqual(self.bash("cat <<EOF\n`cat ./*/a/caption.txt`\nEOF"), "deny")
        self.assertEqual(self.bash("cat <<EOF\n$\\\n(cat ./*/a/caption.txt)\nEOF"), "deny")
        self.assertEqual(self.bash("cat <<EOF\nE\\\nOF\ncat ./*/a/caption.txt\nEOF"), "deny")  # joined delimiter
        self.assertEqual(self.bash("cat <<'EOF'\n$(cat ./*/a/caption.txt)\nEOF"), "allow")  # quoted: literal text
        self.assertEqual(self.bash("bash <<'EOF'\ncat ~/dev/proj/**/caption.txt\nEOF"), "deny")
        self.assertEqual(self.bash("cat <<'EOF' | sh\ncat ./*/a/caption.txt\nEOF"), "deny")
        self.assertEqual(self.bash("bash <<'EOF'\nls src\nEOF"), "allow")
        self.assertEqual(self.bash("bash \\\n  <<'EOF'\ncat ./*/a/caption.txt\nEOF"), "deny")  # continued opener
        self.assertEqual(self.bash("ba\\\nsh <<'EOF'\ncat ./*/a/caption.txt\nEOF"), "deny")  # inside a word
        for command in (">/dev/null bash <<'EOF'", "exec sh <<'EOF'", "cat <<'EOF' | xargs -0 bash -c",
                        ". /dev/stdin <<'EOF'", "awk 1 <<'EOF'", "python3 - <<'EOF'",
                        "cat <<'EOF' | python3", "tee x <<'EOF' |& node", "cat <<'EOF' > >(python3)", "cat <<'EOF' |(python3);"):  # a shell anywhere, or an unknown receiver
            self.assertEqual(self.bash(f"{command}\ncat ./*/a/caption.txt\nEOF"), "deny", command)
        self.assertEqual(self.bash("b\\\nash <<'EOF'\ncat ./*/a/caption.txt\nEOF"), "deny")
        self.assertEqual(self.bash("cat <<'EOF' |\ncat ./*/a/caption.txt\nEOF\nbash"), "deny")  # shell after the body
        self.assertEqual(self.bash("cat \\\n  > out.ts <<'EOF'\n/**\nEOF"), "allow")
        # `<<` in quotes, comments or a here-string opens no heredoc, so the next line is a command.
        for opener in ("echo '<<EOF'", 'echo "<<EOF"', "echo hi # <<EOF", "cat <<< EOF", "python3 -c 'x\n<<EOF'",
                       "cat <<EOF+\nhi\nEOF+", "cat <<'EOF'x\nhi\nEOFx"):
            self.assertEqual(self.bash(f"{opener}\ncat ./*/a/caption.txt"), "deny", opener)
        # Commands after the delimiter are judged as commands.
        self.assertEqual(self.bash("cat > x <<'EOF'\nhi\nEOF\ncat ./*/a/caption.txt"), "deny")

    def test_unrelated_commands_run(self):
        for command in ("ls", "ls -la", "cat src/run.py", "rg SECRET src", "grep -r x src", "find src",
                        "git status", "git commit -m 'update vault runner'", "ls -lr ~/dev"):
            self.assertEqual(self.bash(command), "allow", command)
        self.assertEqual(self.bash("rg SECRET", cwd=self.home / "dotfiles"), "allow")

    def test_a_walk_is_judged_where_it_runs(self):
        away = self.home / "other"
        (away / "sub").mkdir(parents=True)
        for command in (f"cd {away} && rg SECRET", f"cd {away}; find . -type f", f"cd {away} && cd sub && ls -R",
                        f"(cd {away} && grep -r x .)", f"mkdir -p {away} && cd {away} && rg SECRET",
                        f"cd {away} || exit 1; rg SECRET", f"for i in 1 2; do (cd {away} && rg $i); done; true"):
            self.assertEqual(self.bash(command), "allow", command)
        for command in (f"(cd {away}); rg SECRET", f"cd {away} | cat; rg SECRET", f"false && cd {away}; rg SECRET",
                        f"if test -d x; then cd {away}; fi; rg SECRET", f"cd {away}; cd -; rg SECRET",
                        f"cd {away} & rg SECRET", f"for d in a; do rg SECRET; cd {away}; done",
                        f"echo $(cd {away}); rg SECRET", "for i in 1; do rg SECRET; done", "if true; then rg SECRET; fi",
                        "{ rg SECRET; }", "! rg SECRET", "bash -lc 'rg SECRET'", f"cd {away} && (cd {self.repo}; rg SECRET)"):
            self.assertEqual(self.bash(command), "deny", command)
        self.assertEqual(self.bash("ls", cwd=self.repo / "vault"), "deny")
        self.assertEqual(self.bash("cd ../src && ls", cwd=self.repo / "vault"), "allow")

    def test_a_walk_starts_from_the_paths_it_names(self):
        for command in ("grep -rn x src/*.py", "grep -rn -A 3 x src", "grep -rnA3 -e x src", "ls | rg x",
                        "find ~ -maxdepth 1 -name x", "find ~/dev -maxdepth 2", "tree -L 1 ~/dev", "du -sh ~/dev/proj",
                        "cp -r src ~/dev", "rsync -a src/ ~/dev/", "tar -xzf /tmp/x.tgz -C ~/dev", "tar tzf /tmp/x.tgz",
                        "rg x -g '!vault' -g '!other'", "find . -name node_modules -prune -o -name vault -prune -o -print",
                        r"find . \( -name .git -o -name vault \) -prune -o -print",
                        "find . -name '*.py' -not -path '*/vault/*' -print"):
            self.assertEqual(self.bash(command), "allow", command)
        for command in ("grep -rn -A 3 SECRET", "grep -rnA 3 SECRET", "grep -r SECRET ../*", "rg SECRET ~/dev/{proj,other}",
                        "rg SECRET 2>/dev/null", "find ~/dev -maxdepth 3", "rg --file /dev/null ~/dev", "grep -r --file=x vault",
                        "rg --regexp x ~/dev", "rg --files ~/dev", "find ~/dev -maxdepth 1 -exec grep -r x {} +",
                        "tree -L 3 ~/dev", "du ~/dev", "tar -czf /tmp/x.tgz -C ~/dev proj", "cp -r ~/dev /tmp/x",
                        "rg x -g '!vault' -g '*.txt'", "find . -name '*.py' -o -not -path '*/vault/*' -print",
                        "find . -print -not -path '*/vault/*'", "find . -name node_modules -prune -o -print",
                        "cat ~/dev/proj/{vault,src}/a/caption.txt"):
            self.assertEqual(self.bash(command), "deny", command)

    def test_text_is_not_mistaken_for_paths_or_commands(self):
        prose = "**Why:** a tree of x\n\ntree the tool\n/** doc */ **3 **same**\nfind the vault, it's here"
        code = "tree = 2 ** 3\nvault = dict(**opts)\n'/** doc */'\nrg = 1"
        for command in (f"cat > notes.md <<'E'\n{prose}\nE", f"python3 - <<'E'\n{code}\nE", f'python3 -c "{code}"',
                        f"git commit -m \"$(cat <<'E'\n{prose}\nE\n)\"", "git commit -m 'read ~/dev/proj/vault less'",
                        "echo vault", "ls | grep -v vault", "grep -rn '~/dev/proj/vault' src", "ls # find . in vault",
                        "ls src\n# rg SECRET", "sed -n 's/a**b/c/p' src/run.py", "echo $((2 ** 3))",
                        "ssh far 'grep -r x ~/dev/proj/vault'"):
            self.assertEqual(self.bash(command), "allow", command)
        for command in ("echo vault | xargs ls", "ls $(echo vault)", "python3 -c \"import os; os.listdir('vault')\"",
                        "python3 - <<'E'\nopen('vault/a/caption.txt')\nE", 'echo "$(cat vault/a/caption.txt)"',
                        "cat > x.sh <<'E'\nrg SECRET\nE\nbash x.sh", "eval 'rg SECRET'",
                        "ssh localhost 'cat ~/dev/proj/vault/x'", "cat < vault/a/caption.txt",
                        "diff <(cat vault/a/caption.txt) x", "grep -f vault/a/caption.txt src/run.py"):
            self.assertEqual(self.bash(command), "deny", command)

    def test_file_tools(self):
        target = str(self.repo / "vault/a/caption.txt")
        for tool in ("Read", "Edit", "Write"):
            self.assertEqual(self.run_hook(tool, {"file_path": target}), "deny", tool)
        self.assertEqual(self.run_hook("Read", {"file_path": "vault/a/caption.txt"}), "deny")
        self.assertEqual(self.run_hook("Read", {"file_path": str(self.repo / "src/run.py")}), "allow")
        self.assertEqual(self.run_hook("Glob", {"pattern": "**/*.txt"}), "deny")
        self.assertEqual(self.run_hook("Glob", {"pattern": "*.py"}), "allow")
        self.assertEqual(self.run_hook("Glob", {"pattern": "vault/*"}), "deny")
        self.assertEqual(self.run_hook("Grep", {"pattern": "SECRET"}), "deny")
        self.assertEqual(self.run_hook("Grep", {"pattern": "SECRET", "path": "src"}), "allow")

    def test_symlinked_alias_is_denied(self):
        (self.home / "alias").symlink_to(self.repo / "vault")
        self.assertEqual(self.bash("cat ~/alias/a/caption.txt"), "deny")
        self.assertEqual(self.run_hook("Read", {"file_path": str(self.home / "alias/a/caption.txt")}), "deny")

    def test_missing_helper_denies_while_a_list_exists(self):
        broken = self.home / "broken-hooks"
        shutil.copytree(HOOKS, broken, ignore=shutil.ignore_patterns("__pycache__"))
        (broken / "_read_policy.py").unlink()
        self.assertEqual(self.run_hook("Bash", {"command": "ls"}, hooks=broken), "deny")
        self.deny_list.unlink()
        self.assertEqual(self.run_hook("Bash", {"command": "ls"}, hooks=broken), "allow")


if __name__ == "__main__":
    unittest.main()
