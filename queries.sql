-- Annual outlook at the 26 November 2026 snapshot
SELECT p.year,d.name, sum(target_hours) AS target, sum(completed_hours) AS earned,
 sum(booked_hours) AS booked, sum(max(0,target_hours-completed_hours-booked_hours)) AS uncovered_hours
FROM progress p JOIN driver d ON d.id=p.driver_id GROUP BY p.year,d.id ORDER BY p.year,uncovered_hours DESC;
-- Catch-up options for driver 1 in courses with a projected deficit
SELECT s.*,c.title FROM feasible_slots f JOIN session s ON s.id=f.session_id
JOIN course c ON c.id=s.course_id JOIN progress p ON p.driver_id=f.driver_id AND p.course_id=s.course_id
AND p.year=cast(strftime('%Y',s.start) AS INTEGER)
WHERE f.driver_id=1 AND s.start>='2026-11-26' AND p.completed_hours+p.booked_hours<p.target_hours ORDER BY s.start;
