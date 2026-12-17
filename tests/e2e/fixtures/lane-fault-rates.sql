SELECT
    synth_lane,
    sum(CASE WHEN synth_fault = 1 THEN 1 ELSE 0 END) AS fault_count,
    count(*) AS inspection_count,
    100.0 * sum(CASE WHEN synth_fault = 1 THEN 1 ELSE 0 END) / count(*) AS fault_percentage
FROM {project}.parcel_checks
WHERE synth_stamp >= toDateTime('2031-04-13 00:00:00', 'UTC')
  AND synth_stamp < toDateTime('2031-04-13 04:00:00', 'UTC')
GROUP BY synth_lane
ORDER BY fault_percentage DESC, synth_lane ASC;
