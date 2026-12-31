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


Pair this with a page built on [commons.ui.theme()](ui.theme.md#commons.ui.theme), so the chat assets the answers reference are served. In a deployed app, build the agent inside the server function and pass it here, so each session gets its own agent state.

Documents written by the agent open in the chat's drawer, which `shinychat.page_chat()` and `shinychat.chat_ui()` include by default. A page with `drawer=False` does not show them, though the agent still writes them. They read best in a wider drawer than the default, such as `drawer=shinychat.chat_drawer(width=640, open=False)`.

A `client` that is not a commons agent raises `TypeError`: a plain chatlas chat has none of the citation or provenance handling the chat surface renders.

On Posit Connect, viewers can publish a read-only copy of a conversation, document, plot, or table. Shared items are published as the viewer who shares them, so only viewers whose Connect account can publish content can share. Items can only be shared with people who can view the app. Sharing works on a default Connect installation, but administrators may have turned it off.


## Parameters


`id: str`  
The id of the chat element on the page.

`client: Agent`  
A commons agent.

`**kwargs: Any`  
Passed to `shinychat.Chat()`.
