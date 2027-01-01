"""What a test that needs a repository starts from.

[livery.git.testing.seeded][] gives a test repositories of its own
without running git for them: the function that makes them runs once in
the process, and every later test gets a copy. On a Windows runner a
git that reads takes about 25 milliseconds and a push about 125, and a
bare origin with a pushed clone takes six or more.

[livery.git.testing.counting_spawns][] counts the processes a block
starts, so a test can pin how many git runs one call costs.
"""

from __future__ import annotations

from livery.git.testing._seeds import seeded
from livery.git.testing._spawns import counting_spawns

__all__ = ["counting_spawns", "seeded"]
