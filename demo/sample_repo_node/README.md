# notify-service (sample)

The JavaScript repository the triage agent is demonstrated against. It has no
dependencies: the suite runs on the `node:test` runner that ships with Node, so
the sandbox only needs the Node image.

One defect is present on purpose, for the recorded run:

| Run | Defect | File |
| --- | --- | --- |
| 4823 | the total wait is the last delay multiplied, not the sum of every wait | `src/backoff.js` |

```bash
npm install
npm test
```

The suite fails on a clean checkout; that is the point. The recorded log in
`../fixtures` is the output of this run.
