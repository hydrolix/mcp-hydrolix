SELECT
    synth_lane,
    count(*) AS inspection_count,
    count(synth_delay_ms) AS measured_count,
    avg(synth_delay_ms) AS mean_delay_ms
FROM {project}.parcel_checks
WHERE synth_stamp >= toDateTime('2031-04-13 00:00:00', 'UTC')
  AND synth_stamp < toDateTime('2031-04-13 04:00:00', 'UTC')
GROUP BY synth_lane
HAVING count(synth_delay_ms) > 0
ORDER BY mean_delay_ms DESC, synth_lane ASC
LIMIT 2;
