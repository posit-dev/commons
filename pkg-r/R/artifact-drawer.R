# Shows artifacts in shinychat's drawer. The drawer is filled once with a
# <commons-artifact-view>, because every drawer update replaces its content
# wholesale (reloading any iframe); streaming and renders reach the view as
# custom messages instead.
artifact_drawer_server <- function(
  id,
  client,
  share_input = NULL,
  session = shiny::getDefaultReactiveDomain()
) {
  store <- client$artifact_store()
  # A trusted-only agent writes no documents.
  if (is.null(store)) {
    return(invisible(NULL))
  }
  view <- session$ns(id)
  open_input <- paste0(id, "_artifact_open")
  store$link_input <- session$ns(open_input)
  store$link_view <- view

  drawer <- new.env(parent = emptyenv())
  drawer$mounted <- FALSE
  # The id of the document on view, whose title the drawer has.
  drawer$on_view <- NULL

  send <- function(event) {
    session$sendCustomMessage(
      "commons-artifact",
      c(list(view = view), drop_nulls(event))
    )
  }
  show <- function(title) {
    if (drawer$mounted) {
      shinychat::chat_drawer_show(id, title = title, session = session)
    } else {
      shinychat::chat_drawer_show(
        id,
        content = artifact_view_ui(view, share_input),
        title = title,
        session = session
      )
      drawer$mounted <- TRUE
    }
  }

  deliver <- function(event) {
    switch(
      event$type,
      open = ,
      version = ,
      select = {
        drawer$on_view <- event$id
        show(event$title)
      },
      # An update leaves a drawer the user has closed as it is.
      refresh = if (identical(event$id, drawer$on_view)) {
        shinychat::chat_drawer_update(id, title = event$title, session = session)
      },
      reset = {
        drawer$on_view <- NULL
        if (drawer$mounted) {
          shinychat::chat_drawer_hide(id, session = session)
        }
      }
    )
    send(event)
  }
  store$listener <- deliver

  shiny::observeEvent(session$input[[open_input]], {
    artifact <- artifact_get(store, session$input[[open_input]]$artifact)
    if (is.null(artifact)) {
      return()
    }
    deliver(artifact_select_event(
      artifact,
      artifact_streaming_run(store, artifact$id)
    ))
  })
  invisible(NULL)
}

artifact_view_ui <- function(view, share_input = NULL) {
  htmltools::tag(
    "commons-artifact-view",
    list(
      view = view,
      `share-input` = share_input,
      htmltools::div(
        class = "commons-artifact-actions",
        htmltools::div(class = "commons-artifact-status", role = "status"),
        if (!is.null(share_input)) {
          htmltools::tags$button(
            type = "button",
            class = "btn btn-sm btn-outline-secondary commons-artifact-share",
            hidden = NA,
            share_icon(),
            "Share"
          )
        }
      ),
      htmltools::div(class = "commons-artifact-notice", role = "alert"),
      htmltools::div(class = "commons-artifact-body")
    )
  )
}

# Everything the view needs to show a document from scratch. `streaming` is the
# run of a rewrite on view, if there is one. Empty strings rather than NULLs,
# which would arrive as truthy empty objects.
artifact_select_event <- function(artifact, streaming = NULL) {
  title <- artifact$title
  status <- artifact$status
  error <- artifact_failure(artifact)
  html <- artifact$html
  if (!is.null(streaming)) {
    title <- artifact_run_title(streaming)
    error <- streaming$front_error
    status <- if (is.null(error)) "writing" else "failed"
    html <- streaming$sent
  } else if (
    !identical(status, "ready") &&
      !is.null(artifact$run) &&
      !artifact$run$cancelled
  ) {
    # A run sends only the pieces that change, so the view needs the others.
    html <- artifact$run$sent
  }
  c(
    list(type = "select", id = artifact$id, title = title),
    artifact_view_pieces(html),
    list(
      status = status,
      error = error %||% "",
      thumbnail = artifact$thumbnail %||% ""
    )
  )
}

# Every piece of a document, as the view's events send them.
artifact_view_pieces <- function(html) {
  list(
    pieces = lapply(seq_along(html), function(i) {
      list(index = i - 1L, html = html[[i]])
    }),
    count = length(html)
  )
}
