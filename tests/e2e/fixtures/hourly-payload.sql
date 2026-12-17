SELECT
    toStartOfInterval(synth_stamp, INTERVAL 1 HOUR) AS hour_start,
    count(*) AS inspection_count,
    sum(synth_octets) AS payload_bytes,
    sum(synth_octets) / 3600.0 AS bytes_per_second
FROM {project}.parcel_checks
WHERE synth_stamp >= toDateTime('2031-04-13 00:00:00', 'UTC')
  AND synth_stamp < toDateTime('2031-04-13 04:00:00', 'UTC')
GROUP BY hour_start
ORDER BY hour_start ASC;
