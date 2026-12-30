## Agent.chat()


Ask a question and wait for the whole answer.


Usage

``` python
Agent.chat(
    *args,
    echo="output",
    stream=True,
    kwargs=None,
)
```


A reminder queued with [queue_restore_reminder()](Agent.queue_restore_reminder.md#commons.Agent.queue_restore_reminder) rides this turn, and a turn that fails leaves it queued for the next one.

Documents the reply writes are saved after it, in a temporary directory that is deleted with the agent. One that runs with errors gets up to two hidden turns in which the model fixes it.
