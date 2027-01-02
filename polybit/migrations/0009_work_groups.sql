-- Groups: items that must go to different parties, e.g. copies of one job whose answers
-- get compared. `party` is who claimed it (a person, where `worker` is their machine).
ALTER TABLE work_items
    ADD COLUMN group_id BIGINT,
    ADD COLUMN party    BIGINT;

CREATE INDEX work_items_group_idx ON work_items (queue, group_id) WHERE group_id IS NOT NULL;
