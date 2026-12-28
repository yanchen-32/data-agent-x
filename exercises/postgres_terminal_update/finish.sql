-- 只允许仍在运行、且版本与读取时一致的任务进入终态。
UPDATE lab_tasks
SET status = %(target)s,
    state_version = state_version + 1,
    result_text = %(result)s,
    finished_at = clock_timestamp()
WHERE task_id = %(task_id)s
  AND status = 'running'
  AND state_version = %(expected)s
  AND %(target)s IN ('completed', 'cancelled')
RETURNING status, state_version, result_text;
