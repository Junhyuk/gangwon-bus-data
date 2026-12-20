# Gangwon Bus — synthetic QA only

This isolated test branch contains fictional routes 701/702 with QA-prefixed identifiers. It contains no public transit authority data or user data. Not for production. Each cases/ directory has a v1 manifest and six standalone SQLite assets. The corrupt case intentionally contains an invalid Taebaek file to verify rollback.

`bench/` contains only generated QA routes and stops with artificial coordinates, sized for a realistic six-catalog download and import benchmark. It is not a Release and must never be used as live data.
