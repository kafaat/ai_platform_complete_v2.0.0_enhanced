# A9 completion transport only

Do not merge this branch. Start from exactly one matching PR head below. The previous 7f1a16aa and e6350bf0 pairs are historical and do not apply to 635867dc.

| Draft | Base | Final tree |
|---|---|---|
| #2129 | 003df3bb | 81121fe303d8fd97f1140575166de1b6f059ed3f |
| #2130 | 635867dc | b144d038fe0dbcd6a29ddbae283a6325f408cfe4 |
| #2131 | f98b4f36 | 664673886c1c4c545bcad774a4ec32dd022e4887 |

The matching .patch and .bundle are alternative transports of the same changes. Use only one. Verify SHA256SUMS from the transfer directory. For a bundle, use git bundle verify and then git fetch with the bundle path and refs/heads/transfer/<base>. Confirm that FETCH_HEAD^ equals the full PR head, and that FETCH_HEAD^{tree} equals the final tree above. No automatic ref update, merge, or deployment is included.
