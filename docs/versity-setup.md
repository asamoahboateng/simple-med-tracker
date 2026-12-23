# Cloud backup: Versity setup

MedTracker's **☁ Back up** button uploads a compressed copy of the database to Versity.
This guide is for whoever runs the Versity server and builds MedTracker releases.

## Addresses

| What | Address |
|---|---|
| S3 API (what MedTracker talks to) | `https://storage.kalourmade.com` |
| Web console (for people) | `https://storage-console.kalourmade.com` |
| Bucket | `medtracker` |

Both values are in `config.py` (`CLOUD_ENDPOINT`, `CLOUD_BUCKET`).

Each backup is stored as `<computer name>/medtracker_<YYYY-MM-DD_HHMMSS>.db.gz`: the SQLite
database, gzip compressed. There is no passphrase, so any computer with MedTracker can back up
and restore without setup. **The backups are not encrypted**: anyone who can read the bucket
can open them, so keep the bucket private and the keys secret.

Backups made by MedTracker 1.4.x end in `.db.gz.enc` and are encrypted with the passphrase set
on that PC. They are still listed and restore on a computer that saved that passphrase.

The commands below use the AWS CLI (`aws`) and `versitygw`. Run `aws` with the keys of an admin
or of the bucket's owner. More detail: the
[Versity gateway wiki](https://github.com/versity/versitygw/wiki).

## 1. Turn on versioning

A backup that is overwritten or deleted by mistake can then still be recovered. The gateway must
have been started with `--versioning-dir <folder outside the storage root>`; without it the
command answers `VersioningNotConfigured`.

```sh
aws s3api put-bucket-versioning --endpoint-url https://storage.kalourmade.com \
  --bucket medtracker --versioning-configuration Status=Enabled
```

## 2. Give MedTracker's key only what it needs

The access key and secret key are built into every installer, and anyone with an installer can
dig them out. So the key must be allowed to upload, list and download in this one bucket, and
nothing else: no deleting and no other buckets.

Use a separate account with the role `user` that does **not** own the bucket. Admin accounts
ignore bucket policies, so a policy cannot limit them.

```sh
versitygw admin --access <ADMIN_ACCESS_KEY> --secret <ADMIN_SECRET_KEY> \
  --endpoint-url https://storage.kalourmade.com \
  create-user --access <ACCESS_KEY> --secret <SECRET_KEY> --role user
```

`medtracker-policy.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": ["<ACCESS_KEY>"],
      "Action": ["s3:PutObject", "s3:GetObject"],
      "Resource": ["arn:aws:s3:::medtracker/*"]
    },
    {
      "Effect": "Allow",
      "Principal": ["<ACCESS_KEY>"],
      "Action": ["s3:ListBucket"],
      "Resource": ["arn:aws:s3:::medtracker"]
    }
  ]
}
```

```sh
aws s3api put-bucket-policy --endpoint-url https://storage.kalourmade.com \
  --bucket medtracker --policy file://medtracker-policy.json
```

This replaces any policy the bucket already has. The keys go in `.env` (`accesskey=...`,
`secretkey=...`; git-ignored).

## 3. Old backups

MedTracker never deletes backups. Remove old ones on the server when space matters.

## 4. Building releases with the keys

- **Locally:** `build.sh` / `build.bat` / `build-linux.sh` run `scripts/make_cloud_keys.py`, which
  reads `.env` and writes `cloud_keys.py` (git-ignored) into the build.
- **GitHub Actions:** add two repository secrets (Settings → Secrets and variables → Actions):
  `MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY`, with the values from `.env`. (The names are left over
  from the MinIO server used before; they hold the Versity keys.)

Before anything is built, the workflow checks the keys (`scripts/check_cloud_keys.py`): they
must be set and Versity must accept them (one read-only request). A release (tag push) stops there
if they don't, with the reason in the log. A manual run from the Actions tab only warns about
missing keys. Local builds without keys still work; the button then says cloud backup is not
available.

## If a key leaks

1. Make a new key with the same policy (step 2) and remove the old one:
   `versitygw admin ... delete-user --access <OLD_ACCESS_KEY>`.
2. Put the new key in `.env` and the GitHub secrets.
3. Release a new MedTracker version. Older versions can no longer back up until they update.

Whoever has the leaked key could download the backups (they are not encrypted), so act
quickly. The key cannot delete or overwrite them (step 2's policy has no delete).
