-- Step 9: photos.phash (from 002) now holds a 64-bit dHash for G5 near-duplicate detection.
ALTER TABLE photos ADD CONSTRAINT photos_phash_format CHECK (phash IS NULL OR phash ~ '^[0-9a-f]{16}$');
