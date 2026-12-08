## ui.server()


Wire a commons agent to the chat element `id` on the page.


Usage

``` python
ui.server(
    id,
    client,
    **kwargs,
)
```


Pair this with a page built on [commons.ui.theme()](ui.theme.md#commons.ui.theme), so the chat assets the answers reference are served, and give the page a drawer, such as `shinychat.chat_drawer(width=640, open=False)`: the documents the agent writes open there. In a deployed app, build the agent inside the server function and pass it here, so each session gets its own agent state.

A `client` that is not a commons agent raises `TypeError`: a plain chatlas chat has none of the citation or provenance handling the chat surface renders.

On Posit Connect, viewers can publish a read-only copy of a conversation, document, plot, or table. Sharing is available only when the app runs on Posit Connect. Shared items are published as the viewer who shares them, so only viewers whose Connect account can publish content can share. Items can only be shared with people who can view the app. Sharing works on a default Connect installation, but administrators may have turned it off.


## Parameters


`id: str`  
The id of the chat element on the page.

`client: Agent`  
A commons agent.

`**kwargs: Any`  
Passed to `shinychat.Chat()`.
