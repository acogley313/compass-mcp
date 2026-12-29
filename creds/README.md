# Put your .ionapi file(s) here

| File name | Environment |
|---|---|
| `credentials.ionapi` | Production |
| `credentials_trn.ionapi` | Training (TRN) |

You only need the file for the environment you use. The names are the same for every type
of sign-in (browser sign-in, client credentials or password): the server reads the type
from the file. To use a different name, set `IONAPI_FILE` or `IONAPI_FILE_TRN` to it.

Git ignores everything in this folder except this README, so your files are never
committed.
