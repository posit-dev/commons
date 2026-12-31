# Artifacts are Quarto documents the agent writes inside a <artifact>
# tag (see citation_scanner()) and changes with the edit_artifact tool. Each
# saved version is written to its own directory, which is ordinary Quarto
# source a user could deploy as it stands, and rendered in a sandboxed worker.

tool_edit_artifact <- function(private) {
  ellmer::tool(
    function(id, old_string, new_string, replace_all = FALSE) {
      artifact_edit(private$artifacts, id, old_string, new_string, replace_all)
    },
    paste(
      "Edit a document that already exists. Load the artifacts skill before",
      "you use this tool. This tool can't create a document: create one by",
      "writing it in a <artifact> tag in your reply. `old_string`",
      "must appear exactly once in the document's current source, unless",
      "`replace_all` is true; it is replaced with `new_string`.",
      "Edits can change the frontmatter. Each edit saves and renders a new",
      "version, and the result says whether it rendered. To rewrite most of a",
      "document, write the tag again with the same id instead."
    ),
    arguments = list(
      id = ellmer::type_string("The document's id."),
      old_string = ellmer::type_string(
        "Exact text to replace, with enough context to be unique."
      ),
      new_string = ellmer::type_string("The replacement text."),
      replace_all = ellmer::type_boolean(
        "Replace every occurrence of `old_string`.",
        required = FALSE
      )
    ),
    name = "edit_artifact",
    annotations = ellmer::tool_annotations(
      title = "Editing a document",
      icon = bsicons::bs_icon("file-earmark-text"),
      read_only_hint = FALSE
    )
  )
}

# --- the store -----------------------------------------------------------------

# `resolve_input(method, args)` answers a document's call to a `commons`
# method; the store never touches data sources itself.
new_artifact_store <- function(
  resolve_input,
  network = "none",
  protection = "sandbox"
) {
  store <- new.env(parent = emptyenv())
  store$artifacts <- new.env(parent = emptyenv())
  store$streams <- new.env(parent = emptyenv())
  # A closed stream or an edit can still be rendering when the chat is cleared.
  store$runs <- new.env(parent = emptyenv())
  # Documents from a restored conversation, rendered once they're needed.
  store$pending <- new.env(parent = emptyenv())
  store$root <- tempfile("commons-artifacts-")
  store$resolve_input <- resolve_input
  store$network <- network
  store$protection <- protection
  store$listener <- NULL
  store$link_input <- NULL
  store$reminders <- character()
  # Renders of streamed documents, which finish after the reply that wrote them.
  store$settling <- list()
  store
}

artifact_store_reset <- function(store) {
  for (key in ls(store$runs)) {
    artifact_run_cancel(store$runs[[key]])
  }
  store$artifacts <- new.env(parent = emptyenv())
  store$streams <- new.env(parent = emptyenv())
  store$pending <- new.env(parent = emptyenv())
  store$reminders <- character()
  store$settling <- list()
  artifact_notify(store, list(type = "reset"))
  invisible(store)
}

artifact_notify <- function(store, event) {
  if (!is.null(store$listener)) {
    tryCatch(
      store$listener(event),
      error = function(err) cli::cli_warn(conditionMessage(err))
    )
  }
  invisible(NULL)
}

artifact_remind <- function(store, text) {
  store$reminders <- c(store$reminders, text)
  invisible(store)
}

take_artifact_reminders <- function(store) {
  if (is.null(store)) {
    return(list())
  }
  reminders <- store$reminders
  store$reminders <- character()
  lapply(
    reminders,
    function(text) {
      ContentTurnReminder(
        text = paste0("<system-instruction>", text, "</system-instruction>")
      )
    }
  )
}

# How many hidden turns one response may spend fixing its documents.
artifact_followup_limit <- 2L

# Resolves once every streamed document closed since the last call has
# rendered, so the reminders its errors leave are in place.
artifact_store_settled <- function(store) {
  settling <- store$settling
  store$settling <- list()
  promises::promise_all(.list = settling)
}

# Resolves when `promise` settles or the stream is stopped, whichever is
# first. ellmer's controller has no cancel callback, so it's polled.
unless_cancelled <- function(promise, controller, interval = 0.1) {
  promises::promise(function(resolve, reject) {
    done <- FALSE
    finish <- function(...) {
      if (!done) {
        done <<- TRUE
        resolve(NULL)
      }
    }
    promises::then(promise, finish, finish)
    poll <- function() {
      if (done) {
        return()
      }
      if (isTRUE(controller$cancelled)) finish() else later::later(poll, interval)
    }
    poll()
  })
}

# An artifact exists from the moment its tag opens, but only counts as a
# document once it has a version. Getting a restored document renders it.
artifact_get <- function(store, id) {
  if (!rlang::is_string(id)) {
    return(NULL)
  }
  if (is.null(store$artifacts[[id]]) && !is.null(store$pending[[id]])) {
    artifact_materialize(store, id)
  }
  artifact <- store$artifacts[[id]]
  if (is.null(artifact) || length(artifact$versions) == 0) NULL else artifact
}

# The run of a rewrite of `id` that is streaming and on view. An edit made
# meanwhile takes the view from it.
artifact_streaming_run <- function(store, id) {
  run <- store$streams[[id]]
  if (!is.null(run) && artifact_run_shown(run)) run
}

# Resolves once every document has rendered its latest version, rendering
# restored ones that were never opened.
artifact_store_rendered <- function(store) {
  if (is.null(store)) {
    return(promises::promise_resolve(NULL))
  }
  for (id in ls(store$pending)) {
    artifact_get(store, id)
  }
  rendered <- lapply(ls(store$artifacts), function(id) {
    store$artifacts[[id]]$rendered
  })
  promises::promise_all(.list = drop_nulls(rendered))
}

artifact_materialize <- function(store, id, select = TRUE) {
  artifact <- artifact_ensure(store, id)
  n <- length(artifact$versions)
  latest <- artifact$versions[[n]]$source
  artifact$versions <- artifact$versions[-n]
  artifact_commit(store, id, artifact$title, latest, select = select)
  invisible(artifact)
}

# What a saved conversation keeps of its documents: each one's title and the
# source of every version, enough to render it again after a restore, and the
# thumbnail its link showed, which only a render could otherwise recover.
artifact_store_values <- function(store) {
  saved <- lapply(rlang::set_names(ls(store$artifacts)), function(id) {
    artifact <- store$artifacts[[id]]
    if (length(artifact$versions) == 0) {
      return(NULL)
    }
    drop_nulls(list(
      title = artifact$title,
      sources = lapply(artifact$versions, `[[`, "source"),
      thumbnail = artifact$thumbnail
    ))
  })
  pending <- as.list(store$pending)
  c(drop_nulls(saved), pending[setdiff(names(pending), names(saved))])
}

# A separate store holding the same documents, rendered again once needed.
artifact_store_fork <- function(store) {
  fork <- new_artifact_store(
    store$resolve_input,
    network = store$network,
    protection = store$protection
  )
  artifact_store_restore(fork, artifact_store_values(store))
  fork
}

artifact_store_restore <- function(store, values) {
  for (id in names(values)) {
    entry <- values[[id]]
    sources <- as.character(unlist(entry$sources))
    # The id names the version's directory under the store's root.
    if (
      !is_artifact_id(id) ||
        !rlang::is_string(entry$title) ||
        length(sources) == 0 ||
        !is.null(store$artifacts[[id]])
    ) {
      next
    }
    # A document the turns already restored keeps the versions they wrote, and
    # takes the saved thumbnail only if it was drawn from the same version.
    restored <- store$pending[[id]] %||%
      list(title = entry$title, sources = as.list(sources))
    latest <- restored$sources[[length(restored$sources)]]
    if (is_thumbnail(entry$thumbnail) && identical(latest, sources[[length(sources)]])) {
      restored$thumbnail <- entry$thumbnail
    }
    assign(id, restored, envir = store$pending)
    if (!is.null(restored$thumbnail)) {
      artifact_notify(store, list(
        type = "thumbnail",
        id = id,
        src = restored$thumbnail
      ))
    }
  }
  invisible(store)
}

# The documents `turns` wrote, in the form artifact_store_values() returns:
# each tag, and each edit whose result says it was saved, replayed in order
# without rendering. A tag is validated as artifact_commit() does, so a
# rejected one adds no version here either.
artifact_turns_values <- function(turns) {
  values <- list()
  add_version <- function(id, title, source) {
    doc <- tryCatch(
      parse_artifact_document(source),
      commons_artifact_invalid = function(cnd) NULL
    )
    if (!is.null(doc)) {
      values[[id]] <<- list(
        title = doc$frontmatter$title %||% title,
        sources = c(values[[id]]$sources, list(source))
      )
    }
  }
  on_artifact <- function(event) {
    if (identical(event$type, "close")) {
      add_version(event$id, event$title, event$body)
    }
    NULL
  }
  for (turn in turns) {
    if (S7::S7_inherits(turn, ellmer::AssistantTurn)) {
      scanner <- citation_scanner(on_artifact = on_artifact)
      scanner$feed(turn_text(turn))
      scanner$finish()
      next
    }
    for (content in turn@contents) {
      edit <- artifact_saved_edit(content)
      entry <- if (!is.null(edit)) values[[edit$id]]
      if (is.null(entry)) {
        next
      }
      source <- tryCatch(
        apply_artifact_edit(
          entry$sources[[length(entry$sources)]],
          edit$old_string,
          edit$new_string,
          isTRUE(edit$replace_all)
        ),
        error = function(err) NULL
      )
      if (!is.null(source)) {
        add_version(edit$id, entry$title, source)
      }
    }
  }
  values
}

# The arguments of an edit_artifact call whose result says it saved a version.
artifact_saved_edit <- function(content) {
  if (
    !S7::S7_inherits(content, ellmer::ContentToolResult) ||
      is.null(content@request) ||
      !identical(content@request@name, "edit_artifact") ||
      !is.null(content@error)
  ) {
    return(NULL)
  }
  value <- content@value
  if (!rlang::is_string(value) || !startsWith(value, "Saved version ")) {
    return(NULL)
  }
  args <- content@request@arguments
  if (!rlang::is_string(args$id)) NULL else args
}

# The link that replaces a document's tag in a saved turn, shown only when the
# version that tag wrote was saved.
artifact_turn_link <- function(store, event) {
  artifact <- if (!is.null(store)) store$artifacts[[event$id]]
  saved <- vapply(
    artifact$versions,
    function(version) identical(version$source, event$body),
    logical(1)
  )
  if (!any(saved)) {
    return("")
  }
  artifact_link_html(store, event$id)
}

artifact_ensure <- function(store, id) {
  artifact <- store$artifacts[[id]]
  if (is.null(artifact)) {
    artifact <- new.env(parent = emptyenv())
    artifact$id <- id
    artifact$title <- id
    artifact$versions <- list()
    # A restored document keeps its versions, which were never rendered here.
    pending <- store$pending[[id]]
    if (!is.null(pending)) {
      rm(list = id, envir = store$pending)
      artifact$title <- pending$title
      artifact$versions <- lapply(
        pending$sources,
        function(source) list(source = source, dir = NA_character_)
      )
      artifact$thumbnail <- pending$thumbnail
    }
    artifact$units <- list()
    artifact$html <- character()
    artifact$errors <- character()
    artifact$status <- "writing"
    assign(id, artifact, envir = store$artifacts)
  }
  artifact
}

# Shows the version a rewrite replaced when the rewrite makes no version, then
# says why: `refusal` is the reason its document was refused, and `dropped` the
# scanner's event for one that never finished. A first document keeps its
# pieces on view, since they are all there is of it. Nothing is sent when an
# edit has taken the view since the rewrite started.
artifact_give_back_view <- function(store, run, refusal = NULL, dropped = NULL) {
  artifact <- run$artifact
  if (!identical(artifact$run, run)) {
    return(invisible())
  }
  artifact$run <- run$previous
  if (length(artifact$versions)) {
    if (!is.na(artifact_latest_dir(artifact))) {
      artifact_notify_refresh(store, artifact)
    } else if (!is.null(store$listener)) {
      artifact_materialize(store, artifact$id, select = FALSE)
    }
  }
  # A refresh replaces the view's notice, so the reason follows it.
  if (!is.null(refusal)) {
    artifact_refuse(store, artifact$id, refusal)
  }
  if (!is.null(dropped)) {
    artifact_notify(store, dropped)
  }
  invisible()
}

# Redraws a document in the view without changing which one is shown.
artifact_notify_refresh <- function(store, artifact) {
  event <- artifact_select_event(artifact)
  event$type <- "refresh"
  artifact_notify(store, event)
}

# Says why a rewrite or an edit was refused. The document keeps the reason
# until its next version.
artifact_refuse <- function(store, id, reason) {
  artifact <- store$artifacts[[id]]
  if (!is.null(artifact)) {
    artifact$notice <- reason
    reason <- artifact_failure(artifact)
  }
  artifact_notify(store, list(type = "rejected", id = id, error = reason))
}

# Returns a restored document to `pending` when its rewrite was dropped with no
# view to show it in. The rewrite's tag took it out, and the restored version
# has still to render.
artifact_shelve <- function(store, id) {
  artifact <- store$artifacts[[id]]
  if (length(artifact$versions) == 0 || !is.na(artifact_latest_dir(artifact))) {
    return(invisible())
  }
  rm(list = id, envir = store$artifacts)
  entry <- drop_nulls(list(
    title = artifact$title,
    sources = lapply(artifact$versions, `[[`, "source"),
    thumbnail = artifact$thumbnail
  ))
  assign(id, entry, envir = store$pending)
  invisible()
}

artifact_latest_dir <- function(artifact) {
  artifact$versions[[length(artifact$versions)]]$dir
}

artifact_scan_handler <- function(store) {
  function(event) {
    switch(
      event$type,
      open = {
        artifact <- artifact_ensure(store, event$id)
        reopened <- artifact_streaming_run(store, event$id)
        previous <- if (is.null(reopened)) artifact$run else reopened$previous
        if (!is.null(store$streams[[event$id]])) {
          artifact_run_cancel(store$streams[[event$id]])
        }
        run <- new_artifact_run(store, artifact)
        run$previous <- previous
        run$source <- ""
        run$title <- event$title
        assign(event$id, run, envir = store$streams)
        artifact_notify(store, event)
      },
      delta = {
        run <- store$streams[[event$id]]
        run$source <- paste0(run$source, event$text)
        artifact_run_update_throttled(run)
      },
      close = {
        run <- store$streams[[event$id]]
        run$closed <- TRUE
        rm(list = event$id, envir = store$streams)
        committed <- artifact_commit(
          store,
          event$id,
          event$title,
          event$body,
          run = run
        )
        if (!is.null(committed$error)) {
          artifact_give_back_view(store, run, refusal = committed$error)
          artifact_shelve(store, event$id)
          artifact_remind(
            store,
            artifact_rejected_reminder(event$id, committed$error)
          )
          return("")
        }
        # A kept link would keep every earlier version's outputs in memory.
        run$previous <- NULL
        settled <- promises::then(committed$rendered, function(result) {
          if (run$cancelled || !identical(store$artifacts[[event$id]], run$artifact)) {
            return(NULL)
          }
          if (length(result$errors)) {
            artifact_remind(store, artifact_errors_reminder(
              event$id,
              committed$version,
              result$errors
            ))
          }
          NULL
        })
        store$settling[[length(store$settling) + 1L]] <- promises::catch(
          settled,
          function(err) NULL
        )
        artifact_link_html(store, event$id)
      },
      error = {
        run <- if (!is.null(event$id)) store$streams[[event$id]]
        if (is.null(run)) {
          artifact_notify(store, event)
        } else {
          artifact_run_cancel(run)
          rm(list = event$id, envir = store$streams)
          artifact_give_back_view(store, run, dropped = event)
          artifact_shelve(store, event$id)
        }
        artifact_remind(store, artifact_scan_reminder(event))
      }
    )
  }
}

artifact_scan_reminder <- function(event) {
  what <- if (is.null(event$id)) {
    "A document"
  } else {
    sprintf("The document `%s`", event$id)
  }
  why <- switch(
    event$reason,
    malformed = paste(
      "had a malformed opening tag. Start it on its own line as",
      "`<artifact id=\"short-id\" title=\"Title\">`, with a",
      "lowercase id."
    ),
    too_long = "was too long.",
    unclosed = "was never closed with `</artifact>`."
  )
  paste(what, why, "It was not saved.")
}

artifact_rejected_reminder <- function(id, error) {
  sprintf(
    "The document `%s` was not saved: %s Fix it and write it again.",
    id,
    error
  )
}

artifact_errors_reminder <- function(id, version, errors) {
  sprintf(
    paste(
      "Version %d of the document `%s` ran with errors, which the user sees",
      "in the document. Fix them with edit_artifact.\n\n%s"
    ),
    version,
    id,
    paste0("- ", errors, collapse = "\n")
  )
}

# Validates and saves a version, then finishes running it: a streamed
# version's run has been going since its frontmatter arrived, and an edited
# one gets a new run that reuses outputs when its code is unchanged. With
# `select = FALSE`, which renders a restored version again, the view keeps the
# document it shows, and the document keeps why an edit to it was refused.
artifact_commit <- function(store, id, title, source, run = NULL, select = TRUE) {
  doc <- tryCatch(
    parse_artifact_document(source),
    commons_artifact_invalid = function(cnd) cnd
  )
  if (inherits(doc, "condition")) {
    # A refused rewrite's reason follows the version it gives the view back to.
    if (is.null(run)) {
      artifact_refuse(store, id, conditionMessage(doc))
    } else {
      artifact_run_cancel(run)
    }
    return(list(error = conditionMessage(doc)))
  }

  artifact <- artifact_ensure(store, id)
  artifact$title <- doc$frontmatter$title %||% title
  doc$frontmatter$title <- artifact$title
  version <- length(artifact$versions) + 1L
  dir <- file.path(store$root, id, paste0("v", version))
  artifact$versions[[version]] <- list(source = source, dir = dir)
  artifact$status <- "running"
  artifact$write_error <- NULL
  if (select) {
    artifact$notice <- NULL
    artifact_notify(store, list(
      type = "version",
      id = id,
      title = artifact$title,
      version = version
    ))
  } else {
    artifact_notify_refresh(store, artifact)
  }
  # An edit made while the document streamed took the view, and the run sent
  # nothing since.
  if (!is.null(run) && !identical(artifact$run, run)) {
    artifact$run <- run
    artifact_notify(store, c(
      list(type = "pieces", id = id),
      artifact_view_pieces(run$sent)
    ))
  }

  rendered <- tryCatch(
    {
      run <- run %||% artifact_rerun(store, artifact, doc)
      artifact_run_finish(run, source)
    },
    error = function(err) {
      if (!is.null(run)) {
        artifact_run_cancel(run)
      }
      promises::promise_resolve(list(
        html = character(),
        errors = conditionMessage(err)
      ))
    }
  )
  rendered <- promises::then(rendered, function(result) {
    artifact_settle(store, artifact, version, doc, run, result)
  })
  artifact$rendered <- promises::catch(rendered, function(err) NULL)
  list(version = version, rendered = rendered)
}

artifact_rerun <- function(store, artifact, doc) {
  run <- new_artifact_run(store, artifact)
  units <- artifact_units(segment_artifact_body(doc$body))
  signature <- function(units) lapply(units, `[`, c("kind", "text"))
  if (identical(signature(units), signature(artifact$units))) {
    run$units <- artifact$units
    run$queued <- length(units)
  }
  run
}

artifact_settle <- function(store, artifact, version, doc, run, result) {
  if (!is.null(run)) {
    artifact_run_unregister(run)
  }
  if (!identical(store$artifacts[[artifact$id]], artifact) ||
      (!is.null(run) && run$cancelled)) {
    return(result)
  }
  latest <- version == length(artifact$versions)
  # A rewrite of the document can be streaming before it becomes a version, so
  # only the run on view updates the view.
  shown <- latest && (is.null(run) || artifact_run_shown(run))
  if (latest) {
    artifact$html <- result$html
    artifact$errors <- result$errors
    artifact$status <- "ready"
    if (!is.null(run)) {
      artifact$units <- run$units
    }
    artifact$thumbnail <- artifact_thumbnail(artifact$units)
  }
  if (shown) {
    artifact_notify(store, list(
      type = "thumbnail",
      id = artifact$id,
      src = artifact$thumbnail %||% ""
    ))
  }
  result$write_error <- artifact_write_version(
    artifact$versions[[version]]$dir,
    doc,
    artifact_document_html(artifact$title, result$html)
  )
  if (latest) {
    artifact$write_error <- result$write_error
  }
  if (shown) {
    artifact_notify(store, list(
      type = "status",
      id = artifact$id,
      status = "ready",
      error = artifact_failure(artifact)
    ))
  }
  result
}

# Writes a version's files. Returns why they could not be written, or NULL.
artifact_write_version <- function(dir, doc, html) {
  reason <- NULL
  tryCatch(
    withCallingHandlers(
      {
        write_artifact_dir(dir, doc)
        writeLines(html, file.path(dir, "report.html"), useBytes = TRUE)
        NULL
      },
      # A file that won't open names itself and why in a warning. The error
      # that follows says only that it didn't open.
      warning = function(cnd) {
        reason <<- conditionMessage(cnd)
        rlang::cnd_muffle(cnd)
      }
    ),
    error = function(err) reason %||% conditionMessage(err)
  )
}

# What the view's notice says about a document: why it shows nothing, when it
# failed before any of it rendered, or why it is not on disk, and why a later
# rewrite or edit was refused.
artifact_failure <- function(artifact) {
  reasons <- c(
    if (length(artifact$errors) && !length(artifact$html)) {
      artifact$errors[[1]]
    } else if (!is.null(artifact$write_error)) {
      paste("This version could not be saved to disk:", artifact$write_error)
    },
    artifact$notice
  )
  if (length(reasons)) paste(reasons, collapse = " ")
}

artifact_edit <- function(
  store,
  id,
  old_string,
  new_string,
  replace_all = FALSE,
  call = rlang::caller_env()
) {
  artifact <- artifact_get(store, id)
  if (is.null(artifact)) {
    ids <- c(
      Filter(function(id) !is.null(artifact_get(store, id)), ls(store$artifacts)),
      ls(store$pending)
    )
    cli::cli_abort(
      c(
        "There is no document with id {.val {id}}.",
        i = if (length(ids)) "Documents in this conversation: {.val {ids}}.",
        i = paste(
          "To create a document, write it in a",
          "{.code <artifact>} tag in your reply."
        )
      ),
      call = call
    )
  }
  current <- artifact$versions[[length(artifact$versions)]]$source
  source <- apply_artifact_edit(
    current,
    old_string,
    new_string,
    replace_all,
    call = call
  )
  committed <- artifact_commit(store, id, artifact$title, source)
  if (!is.null(committed$error)) {
    cli::cli_abort(
      "The edit was not saved: {committed$error}",
      call = call
    )
  }
  promises::then(committed$rendered, function(result) {
    artifact_edit_result(store, artifact, committed$version, result)
  })
}

artifact_edit_result <- function(store, artifact, version, result) {
  if (!identical(store$artifacts[[artifact$id]], artifact)) {
    return(tool_result(
      "The conversation was cleared before the edit finished.",
      title = "Cancelled edit"
    ))
  }
  value <- sprintf("Saved version %d of `%s`.", version, artifact$id)
  if (!is.null(result$write_error)) {
    value <- paste0(
      value,
      " Its files could not be written, so the user can open it here but not",
      " from disk: ",
      result$write_error
    )
  }
  if (length(result$errors)) {
    value <- paste0(
      value,
      " It ran with errors, which the user sees in the document:\n\n",
      paste0("- ", result$errors, collapse = "\n")
    )
  }
  tool_result(
    value,
    title = sprintf("Edited %s", artifact$title),
    icon = bsicons::bs_icon("file-earmark-text"),
    html = artifact_link_html(store, artifact$id)
  )
}

# Opens the document's latest version, wherever in the chat it appears.
artifact_link_html <- function(store, id) {
  attrs <- c(
    artifact = id,
    view = store$link_view,
    input = store$link_input
  )
  sprintf(
    "<commons-artifact-link %s>%s</commons-artifact-link>",
    paste0(names(attrs), "=\"", escape_attr(attrs), "\"", collapse = " "),
    html_escape(store$artifacts[[id]]$title)
  )
}

# The first plot a cell drew, for the document's link to preview. Only an
# embedded PNG qualifies, so the chat page never fetches anything for it.
artifact_thumbnail <- function(units) {
  pattern <- "<img[^>]*\\ssrc=\"(data:image/png;base64,[A-Za-z0-9+/=]+)\""
  for (unit in units) {
    if (!identical(unit$kind, "cell") || !rlang::is_string(unit$html)) {
      next
    }
    match <- regmatches(unit$html, regexec(pattern, unit$html))[[1]]
    if (length(match)) {
      return(match[[2]])
    }
  }
  NULL
}

is_thumbnail <- function(x) {
  rlang::is_string(x) && startsWith(x, "data:image/png;base64,")
}

# --- documents -----------------------------------------------------------------

artifact_allowed_keys <- c("title", "subtitle", "date", "format")

parse_artifact_document <- function(source, call = rlang::caller_env()) {
  split <- split_artifact_source(source)
  if (is.null(split)) {
    artifact_invalid(
      "unterminated_frontmatter",
      "The frontmatter that opens the document needs a closing `---` line.",
      call = call
    )
  }
  c(
    validate_artifact_frontmatter(split$yaml, call = call),
    list(body = split$body)
  )
}

# NULL until the frontmatter's closing `---` has arrived.
# Frontmatter is optional; a document without it gets the tag's title. While
# the source is still arriving (`complete = FALSE`), NULL means it can't yet
# tell whether frontmatter opens the document or where it ends.
split_artifact_source <- function(source, complete = TRUE) {
  text <- sub("^(?:[ \t]*\n)+", "", gsub("\r\n", "\n", source), perl = TRUE)
  if (!startsWith(text, "---")) {
    if (!complete && startsWith("---", text)) {
      return(NULL)
    }
    return(list(yaml = "", body = text))
  }
  match <- regexec(
    "(?s)^---[ \t]*\n(?:(.*?)\n)??(?:---|\\.\\.\\.)[ \t]*(?:\n|$)",
    text,
    perl = TRUE
  )[[1]]
  if (match[[1]] == -1L) {
    return(NULL)
  }
  yaml <- if (attr(match, "match.length")[[2]] > 0) {
    substr(text, match[[2]], match[[2]] + attr(match, "match.length")[[2]] - 1L)
  } else {
    ""
  }
  list(
    yaml = yaml,
    body = substr(text, attr(match, "match.length")[[1]] + 1L, nchar(text))
  )
}

validate_artifact_frontmatter <- function(yaml_text, call = rlang::caller_env()) {
  front <- tryCatch(
    yaml::yaml.load(yaml_text, eval.expr = FALSE, handlers = yaml12_booleans()),
    error = function(err) err
  )
  if (inherits(front, "error")) {
    artifact_invalid(
      "invalid_yaml",
      "The frontmatter is not valid YAML: {conditionMessage(front)}",
      call = call
    )
  }
  front <- front %||% rlang::set_names(list())
  if (!is_mapping(front)) {
    artifact_invalid(
      "invalid_yaml",
      "The frontmatter must be a YAML mapping.",
      call = call
    )
  }

  disallowed <- setdiff(names(front), artifact_allowed_keys)
  if (length(disallowed)) {
    artifact_invalid(
      "disallowed_key",
      "The frontmatter may only set {.field {artifact_allowed_keys}}, not
       {.field {disallowed}}. The format, theme, and execution options are
       set for you.",
      call = call
    )
  }
  for (key in intersect(c("title", "subtitle", "date"), names(front))) {
    if (!rlang::is_string(front[[key]])) {
      artifact_invalid(
        "invalid_value",
        "The frontmatter's {.field {key}} must be text.",
        call = call
      )
    }
  }
  if (!is.null(front$format) && !identical(front$format, "html")) {
    artifact_invalid(
      "disallowed_format",
      "The frontmatter's {.field format} can only be {.val html}; its options are set
       for you.",
      call = call
    )
  }
  list(frontmatter = front)
}

apply_artifact_edit <- function(
  source,
  old_string,
  new_string,
  replace_all = FALSE,
  call = rlang::caller_env()
) {
  replace_all <- isTRUE(replace_all)
  n <- if (nzchar(old_string)) {
    lengths(regmatches(source, gregexpr(old_string, source, fixed = TRUE)))
  } else {
    0L
  }
  if (n == 0L) {
    artifact_invalid(
      "no_match",
      "{.arg old_string} does not appear in the document's current source.",
      call = call
    )
  }
  if (identical(old_string, new_string)) {
    artifact_invalid(
      "unchanged",
      "{.arg old_string} and {.arg new_string} are identical.",
      call = call
    )
  }
  if (n > 1L && !replace_all) {
    artifact_invalid(
      "multiple_matches",
      "{.arg old_string} appears {n} times. Include more context to make it
       unique, or set {.arg replace_all}.",
      call = call
    )
  }
  if (replace_all) {
    gsub(old_string, new_string, source, fixed = TRUE)
  } else {
    sub(old_string, new_string, source, fixed = TRUE)
  }
}

artifact_invalid <- function(slug, message, call = rlang::caller_env()) {
  cli::cli_abort(
    message,
    class = "commons_artifact_invalid",
    slug = slug,
    call = call,
    .envir = parent.frame()
  )
}

# YAML 1.1 reads `n`, `y`, `on`, and `off` as booleans, which would turn a
# subtitle of `On` into `TRUE` and a metric view join's `on:` key into `TRUE`.
# Quarto and the warehouses read YAML 1.2, where only true and false are.
yaml12_booleans <- function() {
  list(
    "bool#yes" = function(x) if (tolower(x) == "true") TRUE else x,
    "bool#no" = function(x) if (tolower(x) == "false") FALSE else x
  )
}

is_mapping <- function(x) {
  is.list(x) &&
    !is.data.frame(x) &&
    (length(x) == 0 || (!is.null(names(x)) && all(nzchar(names(x)))))
}

# --- the document's commons ----------------------------------------------------

# The methods a document's `commons` offers: the trusted calculations, and
# read-only SQL for what they don't cover.
artifact_commons_methods <- c("measure", "metrics", "calculation", "run_sql")

# Answers a document's `commons$<method>(...)` on the real commons. Requests
# come from the sandbox, so only plain values pass in and only tables and
# vectors pass out: a plot, for one, would carry its environment with it.
resolve_artifact_input <- function(commons, method, args) {
  if (!rlang::is_string(method) || !method %in% artifact_commons_methods) {
    cli::cli_abort(
      "Documents can call {.code commons${artifact_commons_methods}()} only.",
      call = NULL
    )
  }
  if (!is.list(args) || !is_plain_value(args)) {
    cli::cli_abort(
      "Arguments must be strings, numbers, or lists of them.",
      call = NULL
    )
  }
  value <- do.call(commons[[method]], args)
  if (identical(method, "measure")) {
    value <- artifact_measure_data(value)
  }
  if (is.data.frame(value)) {
    return(as.data.frame(value))
  }
  if (is.atomic(value) && !is.null(value) && is_plain_value(unclass(value))) {
    return(value)
  }
  cli::cli_abort(
    "It returned neither a table nor a value, which documents can't use.",
    call = NULL
  )
}

is_plain_value <- function(x) {
  if (!all(names(attributes(x)) %in% "names")) {
    return(FALSE)
  }
  if (is.null(x) || is.atomic(x)) {
    return(TRUE)
  }
  is.list(x) && all(vapply(x, is_plain_value, logical(1)))
}

# The data behind a measure's value, as call_measure registers it for run_r.
artifact_measure_data <- function(value) {
  if (S7::S7_inherits(value, ellmer::ContentToolResult)) {
    value <- if (is.null(value@error)) value@extra$data
  }
  value <- collect_lazy_table(value)
  if (is_gt_table(value)) {
    value <- recover_gt_table_data(value)
  }
  value
}

write_artifact_dir <- function(dir, doc) {
  dir.create(dir, recursive = TRUE, showWarnings = FALSE)
  writeLines(artifact_quarto_yml(), file.path(dir, "_quarto.yml"))
  writeLines(
    artifact_qmd(doc$frontmatter, doc$body),
    file.path(dir, "report.qmd"),
    useBytes = TRUE
  )
  invisible(dir)
}

artifact_qmd <- function(frontmatter, body) {
  paste0("---\n", yaml::as.yaml(frontmatter), "---\n\n", body)
}

artifact_quarto_yml <- function() {
  c(
    "project:",
    "  type: default",
    "format:",
    "  html:",
    "    embed-resources: true",
    "    code-fold: true",
    "    code-summary: \"Code\"",
    "    df-print: kable",
    "    fontsize: 0.9em",
    "execute:",
    "  warning: false",
    "  message: false"
  )
}

# Outside a stream nothing projects the reply, so `$chat()` saves the
# documents in the turns it added after the fact and says where they were
# written.
save_turn_artifacts <- function(store, turns) {
  if (is.null(store)) {
    return(invisible())
  }
  committed <- list()
  unread <- character()
  on_artifact <- function(event) {
    if (identical(event$type, "error")) {
      unread <<- c(unread, artifact_scan_reminder(event))
    } else if (identical(event$type, "close")) {
      committed[[length(committed) + 1L]] <<- c(
        list(id = event$id),
        artifact_commit(store, event$id, event$title, event$body)
      )
    }
    NULL
  }
  for (turn in Filter(function(x) S7::S7_inherits(x, ellmer::AssistantTurn), turns)) {
    scanner <- citation_scanner(on_artifact = on_artifact)
    scanner$feed(turn_text(turn))
    scanner$finish()
  }

  for (problem in unread) {
    artifact_remind(store, problem)
    cli::cli_warn("{problem}")
  }
  for (item in committed) {
    if (!is.null(item$error)) {
      artifact_remind(store, artifact_rejected_reminder(item$id, item$error))
      cli::cli_warn("Document {.val {item$id}} was not saved: {item$error}")
      next
    }
    result <- wait_for_promise(item$rendered)
    path <- file.path(
      artifact_get(store, item$id)$versions[[item$version]]$dir,
      "report.html"
    )
    written <- is.null(result$write_error)
    if (!written) {
      cli::cli_warn(
        "Document {.val {item$id}} could not be written: {result$write_error}"
      )
    }
    if (length(result$errors)) {
      artifact_remind(
        store,
        artifact_errors_reminder(item$id, item$version, result$errors)
      )
      cli::cli_warn(c(
        if (written) {
          "Document {.val {item$id}} ran with errors; see {.file {path}}."
        } else {
          "Document {.val {item$id}} ran with errors."
        },
        rlang::set_names(gsub("([{}])", "\\1\\1", result$errors), "x")
      ))
    } else if (written) {
      cli::cli_inform("Knitted {.val {item$id}} to {.file {path}}.")
    }
  }
  invisible()
}

turn_text <- function(turn) {
  texts <- Filter(function(x) S7::S7_inherits(x, ellmer::ContentText), turn@contents)
  paste(vapply(texts, function(x) x@text, character(1)), collapse = "")
}

wait_for_promise <- function(promise) {
  done <- FALSE
  value <- NULL
  promises::then(
    promise,
    function(result) {
      value <<- result
      done <<- TRUE
    },
    function(err) {
      value <<- list(error = conditionMessage(err))
      done <<- TRUE
    }
  )
  while (!done) {
    later::run_now(0.1)
  }
  value
}
