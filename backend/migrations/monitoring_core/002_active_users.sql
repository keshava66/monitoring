-- Who is using the app right now. In the database rather than in memory, so
-- every backend process and instance counts the same people.

CREATE TABLE active_users (
    email     text        PRIMARY KEY,
    last_seen timestamptz NOT NULL
);
CREATE INDEX active_users_last_seen_idx ON active_users (last_seen DESC);
