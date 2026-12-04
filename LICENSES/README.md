# License index

This repository uses licenses by file and component. `MIT.txt` contains the
MIT license for original project work, copyright (c) 2026 cam contributors.
The repository root `LICENSE`, named `PROJECT-LICENSE` in generated packages,
contains the same project license. Existing file-specific notices take
precedence.

| Tracked paths | License and attribution |
| --- | --- |
| `src/`, `include/`, `tools/`, `scripts/`, `tests/`, `skills/` | Original project work, MIT |
| `configs/`, `deploy.json`, `Makefile` | Original project build and deployment configuration, MIT |
| `board/hi3516cv610/overlay/`, `board/hi3516cv610/rescue/`, board image recipes and module lists | Original project integration, MIT |
| Project documentation and repository metadata | Original project work, MIT |
| `board/hi3516cv610/patches/linux/*.patch` | Linux-derived changes, GPL-2.0-only. Patch headers identify project authors and sources. |
| `board/hi3516cv610/patches/linux-rt/*.patch` | Linux PREEMPT_RT changes and CV610 adaptation, GPL-2.0-only. Upstream source, version and hashes are in the patch header. Original kernel file notices remain applicable to included context. |
| `board/hi3516cv610/patches/rt-media/*.patch` | OpenHisilicon OSAL changes, GPL-3.0-only under the pinned upstream kernel-module declaration. Source files carry Copyright (c), 2001-2025, Shenshu Tech. Co., Ltd. |
| `LICENSES/*.txt` | Verbatim license texts, governed by their own copying terms |

The `.gitattributes` files in patch directories are original project metadata
under MIT. Patch context retains the copyright and license of its source
file. This index does not change upstream terms or assign project copyright
to third-party material.

External sources and binary inputs are outside the tracked source tree. Their
origins and component-specific terms are recorded in
[`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md). Generated packages include
this directory and the third-party notices alongside `PROJECT-LICENSE`.
