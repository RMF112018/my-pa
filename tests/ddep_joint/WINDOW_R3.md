# From when you read

This adds one key to the format of your return (`RETURN.json`). Everything else stays.

Each entry of `lanes` also has `"read_from"`: the UTC time from which you read that lane and scope.

- Copy it from `search_window_start` of the assignment only if you read everything from then to the cutoff.
- If you read from another time, write that time. It will be held, and that is right.
- If the assignment says "all dates; no limit back in time", write `null`.
- If you do not know from when you read, leave the key out. Never work it out afterwards.
