# Branch archive 2026-12-05

This commit keeps every deleted branch reachable: each one is a parent of this commit.
Restore a branch: find its sha in ARCHIVED_BRANCHES.tsv, then
`git push origin <sha>:refs/heads/<branch>`.
