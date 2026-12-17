# livery-extensions-lfs

Git LFS for the livery workshop. Listed as `lfs` in a workspace's
`[workspace] extensions`, it pins git-lfs in the lock and, on every
`fm sync`, installs LFS's hooks and filter in the checkout and downloads
any unsmudged LFS pointers through the pinned tool.
