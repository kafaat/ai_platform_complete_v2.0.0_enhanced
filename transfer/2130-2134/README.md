# A9 completion for two independent drafts

Use 5b419773 only for #2130 and c26cde5c only for #2134. No merge, workflow changes, migration or deployment. Do not combine these stacks. The old 635867dc, d32c4e1b and f98b4f36 payloads do not apply here.

Each line of targets gives the required full parent, expected tree and completion commit, respectively. From a repository with the matching parent, set dir to the absolute path of this extracted folder. Run the following in a Bash shell to verify both routes. Use the corresponding row alone if you have only one parent.

```bash
set -eu
(cd "$dir" && sha256sum -c SHA256SUMS)
while read -r base tree commit; do
  short=${base:0:8}
  bundle="$dir/Completion_$short.bundle"
  git bundle verify "$bundle"
  git fetch --no-tags --no-write-fetch-head "$bundle" "refs/heads/evidence/$short"
  test "$(git rev-parse "$commit^")" = "$base"
  test "$(git rev-parse "$commit^{tree}")" = "$tree"
  (
    tmp=$(mktemp -d)
    trap 'rm -f "$tmp/index"; rmdir "$tmp"' EXIT
    export GIT_INDEX_FILE="$tmp/index"
    git read-tree "$base"
    git apply --cached --whitespace=nowarn "$dir/Completion_$short.patch"
    test "$(git write-tree)" = "$tree"
    git diff --cached --name-only "$base"
  )
done < "$dir/targets"
```

The check leaves the checkout and branches unchanged. Each verified commit is a single fast-forward from the exact head indicated. Each patch is an alternative representation of the same nine generated files. Stop on any head change and regenerate from the new branch. No source or SQL changes are carried in this folder.
