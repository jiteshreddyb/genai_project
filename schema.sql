CREATE TABLE driver(id INTEGER PRIMARY KEY,name TEXT NOT NULL,shift_group TEXT NOT NULL,nationality TEXT NOT NULL);
CREATE TABLE trainer(id INTEGER PRIMARY KEY,name TEXT NOT NULL);
CREATE TABLE course(id INTEGER PRIMARY KEY,title TEXT NOT NULL);
CREATE TABLE qualification(trainer_id REFERENCES trainer,course_id REFERENCES course,PRIMARY KEY(trainer_id,course_id));
CREATE TABLE target(driver_id REFERENCES driver,course_id REFERENCES course,year INTEGER,hours INTEGER NOT NULL CHECK(hours>0),PRIMARY KEY(driver_id,course_id,year));
CREATE TABLE shift(id INTEGER PRIMARY KEY,driver_id INTEGER NOT NULL REFERENCES driver,start TEXT NOT NULL,end TEXT NOT NULL,CHECK(start<end));
CREATE TABLE trainer_window(trainer_id INTEGER NOT NULL REFERENCES trainer,start TEXT NOT NULL,end TEXT NOT NULL,CHECK(start<end),PRIMARY KEY(trainer_id,start));
CREATE TABLE session(id INTEGER PRIMARY KEY,trainer_id INTEGER NOT NULL,course_id INTEGER NOT NULL,start TEXT NOT NULL,end TEXT NOT NULL,capacity INTEGER NOT NULL CHECK(capacity>0),CHECK(start<end),FOREIGN KEY(trainer_id,course_id) REFERENCES qualification);
CREATE TABLE attendance(driver_id INTEGER NOT NULL REFERENCES driver,session_id INTEGER NOT NULL REFERENCES session,status TEXT NOT NULL CHECK(status IN ('booked','present','absent','cancelled')),PRIMARY KEY(driver_id,session_id));
CREATE INDEX shift_lookup ON shift(driver_id,start);
CREATE INDEX session_roster ON attendance(session_id,status);
CREATE VIEW progress AS SELECT t.driver_id,t.course_id,t.year,t.hours AS target_hours,
coalesce(sum(CASE WHEN a.status='present' THEN (unixepoch(s.end)-unixepoch(s.start))/3600.0 END),0) AS completed_hours,
coalesce(sum(CASE WHEN a.status='booked' THEN (unixepoch(s.end)-unixepoch(s.start))/3600.0 END),0) AS booked_hours
FROM target t LEFT JOIN session s ON s.course_id=t.course_id AND strftime('%Y',s.start)=cast(t.year AS text)
LEFT JOIN attendance a ON a.session_id=s.id AND a.driver_id=t.driver_id GROUP BY t.driver_id,t.course_id,t.year
/* progress(driver_id,course_id,year,target_hours,completed_hours,booked_hours) */;
CREATE VIEW open_seats AS SELECT s.*,s.capacity-count(a.driver_id) AS seats_left FROM session s LEFT JOIN attendance a ON a.session_id=s.id AND a.status IN ('present','booked') GROUP BY s.id
/* open_seats(id,trainer_id,course_id,start,"end",capacity,seats_left) */;
CREATE VIEW feasible_slots AS SELECT d.id AS driver_id,s.id AS session_id FROM driver d JOIN open_seats s ON s.seats_left>0
WHERE NOT EXISTS(SELECT 1 FROM attendance a WHERE a.driver_id=d.id AND a.session_id=s.id AND a.status IN ('present','booked'))
AND NOT EXISTS(SELECT 1 FROM shift w WHERE w.driver_id=d.id AND datetime(w.start,'-2 hours')<s.end AND datetime(w.end,'+2 hours')>s.start)
AND NOT EXISTS(SELECT 1 FROM attendance a JOIN session x ON x.id=a.session_id WHERE a.driver_id=d.id AND a.status IN ('present','booked') AND x.start<s.end AND x.end>s.start)
/* feasible_slots(driver_id,session_id) */;
