# @staticimports pkg:staticimports
#   is_installed

# Trajectory capture rides on OpenTelemetry: ellmer emits GenAI-semconv chat
# spans carrying the full message history, stamped with
# `gen_ai.conversation.id` from the client's `conversation_id` binding
# (allocated by shinychat at first submission), and commons adds a per-turn
# wrapper span so each turn's spans parent together.
# On Posit Connect, spans land in the content observability
# store (enable Content Observability in the content's Advanced settings);
# locally, they land in NDJSON files via otelsdk's file exporter.

# Called once per agent. Returns TRUE when tracing is live and
# conversation spans should be stamped.
new_trajectory_tracing <- function(
  log,
  share_with = NULL,
  call = rlang::caller_env()
) {
  rlang::check_bool(log, call = call)
  check_share_with(share_with, call = call)

  if (!log) {
    if (!is.null(share_with)) {
      cli::cli_warn(
        "{.arg share_with} only applies when {.code log = TRUE}; ignoring it."
      )
    }
    return(FALSE)
  }

  warn_if_connect_tracing_unsupported()
  warn_if_content_capture_not_deployed()

  if (!is_installed("otel")) {
    cli::cli_warn(c(
      "Trajectory logging requires the {.pkg otel} package.",
      i = "Install {.pkg otel} (and {.pkg otelsdk}) to enable it."
    ))
    return(FALSE)
  }

  if (
    is_installed("promises") && !is_installed("promises", version = "1.5.0")
  ) {
    cli::cli_warn(c(
      "Concurrent conversations may be logged under the wrong conversation
       with {.pkg promises} older than 1.5.0.",
      i = "Update {.pkg promises} to 1.5.0 or later."
    ))
  }

  if (!otel::is_tracing_enabled()) {
    if (is_connect_runtime()) {
      enable_content_observability()
    }
    return(FALSE)
  }

  if (!content_capture_enabled()) {
    return(FALSE)
  }

  if (!is.null(share_with)) {
    share_trajectory_access(share_with)
  }

  TRUE
}

warn_if_connect_tracing_unsupported <- function() {
  if (!is_connect_runtime()) {
    return(invisible(NULL))
  }

  settings <- connect_tracing_server_settings()
  version <- parse_connect_version(settings$version)
  if (!is.null(version) && version < numeric_version(connect_minimum_version)) {
    cli::cli_warn(c(
      paste0(
        "This server is running Connect ",
        settings$version,
        ", but trajectory logging requires Connect >= ",
        connect_minimum_version,
        "."
      ),
      i = "Please ask your server administrator to upgrade."
    ))
  } else if (identical(settings$allow_content_instrumentation, FALSE)) {
    cli::cli_warn(c(
      "Trajectory logging is disabled by this Posit Connect server's
       configuration.",
      i = connect_server_tracing_hint()
    ))
  }
  invisible(NULL)
}

# Check before the compatibility fallback mutates this process's environment.
warn_if_content_capture_not_deployed <- function() {
  if (!is_connect_runtime()) {
    return(invisible(NULL))
  }

  current <- Sys.getenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
  if (tolower(current) %in% c("true", "1")) {
    return(invisible(NULL))
  }

  cli::cli_warn(c(
    "Trajectory logging requires additional deployment setup.",
    i = "Include
         {.code OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT} in the
         {.arg envVars} argument to {.fn rsconnect::deployApp}, then redeploy."
  ))
  invisible(NULL)
}

# Start and activate a span for the calling frame's lifetime, ending when it
# exits. Unlike trajectory logging, these setup spans aren't gated behind
# `log = TRUE`: they cover product setup (data source and agent construction),
# not conversation content, and otel's default tracer provider is a no-op
# until an exporter is configured, so this is cheap even when tracing is off.
local_commons_span <- function(
  name,
  attributes = NULL,
  envir = parent.frame()
) {
  if (!is_installed("otel")) {
    return(invisible(NULL))
  }
  otel::start_local_active_span(
    name,
    attributes = attributes,
    tracer = otel::get_tracer("co.posit.r-package.commons"),
    activation_scope = envir
  )
}

# Attributes are best set at span creation (samplers can only see those), but
# some, like a row count, are only known after the work the span covers has
# started. `span` is NULL when otel isn't installed; no-op then.
commons_span_set_attribute <- function(span, name, value) {
  if (!is.null(span)) {
    span$set_attribute(name, value)
  }
  invisible(NULL)
}

# Both attributes are set as the span starts, where samplers can see them.
record_provenance_span <- function(tag, decisions) {
  attributes <- list(
    "commons.citation.candidates" = jsonlite::toJSON(
      decisions,
      auto_unbox = TRUE
    )
  )
  if (!is.na(tag)) {
    attributes[["commons.provenance.tag"]] <- tag
  }
  span <- otel::start_span(
    "commons_provenance",
    attributes = attributes,
    tracer = otel::get_tracer("co.posit.r-package.commons")
  )
  otel::end_span(span)
  invisible(NULL)
}

check_share_with <- function(share_with, call = rlang::caller_env()) {
  if (!is.null(share_with) && !is.character(share_with)) {
    cli::cli_abort(
      "{.arg share_with} must be a character vector of Connect usernames.",
      call = call
    )
  }
  invisible(NULL)
}

# Start a conversation-turn span, activate it for `envir`'s lifetime, and end
# it when `envir` exits. ellmer creates its `invoke_agent` span synchronously
# on the first pull of a chat/stream, while this span is active, so it becomes
# the parent; everything below it uses explicit parents. The promise domain
# swaps the active span in and out around promise callbacks so concurrent
# conversations (e.g. multiple Shiny sessions) don't cross-parent.
local_conversation_turn_span <- function(
  user = trajectory_user(),
  envir = parent.frame()
) {
  if (!is_installed("otel") || !otel::is_tracing_enabled()) {
    return(invisible(NULL))
  }

  span <- otel::start_span(
    "commons_conversation_turn",
    attributes = if (!is.na(user)) list("commons.connect.user" = user),
    tracer = otel::get_tracer("co.posit.r-package.commons")
  )
  if (is_installed("promises", version = "1.5.0")) {
    promises::local_otel_promise_domain(envir)
  }
  otel::local_active_span(span, activation_scope = envir)
  defer(otel::end_span(span), envir)

  invisible(span)
}

# The asker of a turn: the Connect user GUID, which is the `sub` claim of the
# session token that Connect sends with each request. The user name that Shiny
# reports is never used, so the value is always a GUID. `NA_character_` when
# the session has no token or the token has no usable `sub`.
trajectory_user <- function(
  session = if (is_installed("shiny")) shiny::getDefaultReactiveDomain()
) {
  guid_of_session_token(session$request$HTTP_POSIT_CONNECT_USER_SESSION_TOKEN)
}

guid_of_session_token <- function(token) {
  sub <- session_token_claims(token)[["sub"]]
  if (!rlang::is_string(sub) || !nzchar(sub)) {
    return(NA_character_)
  }
  sub
}

# The claims of a Connect session token as a named list, or NULL unless the
# token has readable ones. Total: no input makes it raise, because it runs on
# the turn path.
#
# posit-sdk-py's `visitor_guid_from_token` is the reference for these rules,
# and the shared cases in `tests/shared/traces.json` keep this and the Python
# package's reader equal to them.
#
# The token signature is not checked. Connect strips any copy of this header
# that a client sends and sets its own, and the app is reachable only through
# the Connect proxy, so the header value is Connect's.
session_token_claims <- function(token) {
  if (!rlang::is_string(token)) {
    return(NULL)
  }
  tryCatch(
    suppressWarnings(decode_token_claims(token)),
    error = function(cnd) NULL
  )
}

decode_token_claims <- function(token) {
  # `useBytes` keeps a header that is not valid in the locale from raising.
  parts <- regmatches(
    token,
    regexec("^[^.]*\\.([^.]*)\\.[^.]*$", token, useBytes = TRUE)
  )[[1]]
  alphabet <- "^[A-Za-z0-9_+/-]*=*$"
  if (length(parts) == 0 || !grepl(alphabet, parts[[2]], useBytes = TRUE)) {
    return(NULL)
  }
  # The padding may be absent or exact; any other padding is refused.
  body <- sub("=+$", "", parts[[2]])
  padding <- strrep("=", -nchar(body) %% 4)
  if (!parts[[2]] %in% c(body, paste0(body, padding))) {
    return(NULL)
  }
  encoded <- chartr("-_", "+/", paste0(body, padding))
  text <- rawToChar(jsonlite::base64_dec(encoded))
  # Only UTF-8 without a byte order mark, as in the Python package.
  if (!validUTF8(text) || startsWith(text, "\ufeff")) {
    return(NULL)
  }
  claims <- jsonlite::fromJSON(text, simplifyVector = FALSE)
  if (is.list(claims) && !is.null(names(claims))) claims else NULL
}

# ellmer reads this semconv setting when its namespace loads. Refresh its cache
# as a compatibility fallback, while still directing users to persistent setup.
content_capture_enabled <- function() {
  current <- Sys.getenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
  if (tolower(current) %in% c("true", "1")) {
    return(TRUE)
  }

  if (!nzchar(current)) {
    Sys.setenv(OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT = "true")
    refreshed <- refresh_ellmer_otel_cache()
    if (!refreshed) {
      Sys.unsetenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
    }
  } else {
    refreshed <- FALSE
  }

  refreshed
}

refresh_ellmer_otel_cache <- function() {
  tryCatch(
    {
      utils::getFromNamespace("otel_cache_tracer", "ellmer")()
      TRUE
    },
    error = function(err) FALSE
  )
}

# Tracing is off on Connect either because this content's Content
# Observability setting is off or because the server disallows content
# instrumentation. The setting is editable over the API with the ephemeral,
# owner-scoped CONNECT_API_KEY that Connect provides to running content
# (Applications.DefaultAPIKeyEnv, on by default), so flip it on here rather
# than sending the publisher to the dashboard. This process still can't
# trace -- Connect only injects the exporter configuration into processes
# started after enablement -- so warn about the restart and leave tracing
# off. Attempted once per process: agents are typically constructed per
# Shiny session, and each would otherwise repeat the API calls.
enable_content_observability <- function() {
  if (isTRUE(observability$attempted)) {
    return(invisible(NULL))
  }
  observability$attempted <- TRUE

  toggled <- tryCatch(
    {
      client <- connect_client()
      guid <- connect_content_guid()
      already_on <- isTRUE(connect_content(client, guid)$otel_enabled)
      if (!already_on) {
        connect_enable_otel(client, guid)
      }
      if (already_on) "already_on" else "toggled"
    },
    error = function(err) NULL
  )

  if (is.null(toggled)) {
    warn_tracing_disabled()
    return(invisible(NULL))
  }

  cli::cli_warn(c(
    if (toggled == "toggled") {
      "Enabled {.emph Content Observability} for this content, but this
       process started without it."
    } else {
      "{.emph Content Observability} is enabled for this content, but this
       process started without OpenTelemetry tracing."
    },
    i = "Trajectory logging will begin once the content restarts."
  ))
  invisible(NULL)
}

observability <- new.env(parent = emptyenv())

warn_tracing_disabled <- function() {
  if (!is_connect_runtime()) {
    return(invisible(NULL))
  }
  cli::cli_warn(c(
    "Trajectory logging is enabled but OpenTelemetry tracing is not active.",
    i = connect_content_tracing_hint()
  ))
  invisible(NULL)
}

connect_tracing_server_settings <- function(client = NULL) {
  # This endpoint is internal, so any failure or missing field means unknown.
  settings <- tryCatch(
    {
      client <- client %||% connect_client()
      connect_server_settings(client)
    },
    error = function(err) NULL
  )
  if (!is.list(settings)) {
    return(NULL)
  }
  settings
}

connect_content_tracing_hint <- function() {
  "In this content's {.emph Settings > Monitoring > Traces} panel on Posit
   Connect, select {.emph Enabled}, then redeploy or restart the content."
}

connect_server_tracing_hint <- function() {
  "Ask your server administrator to set {.code OpenTelemetry.Enabled = true}
   and {.code OpenTelemetry.AllowContentInstrumentation = true} in the Connect
   configuration, then restart Connect."
}

commons_traces_dir <- function() {
  Sys.getenv(
    "COMMONS_TRACES_DIR",
    unset = file.path(tempdir(), "commons-traces")
  )
}

# Grant `share_with` users access to this content's traces. Reading traces
# requires editor-level access, so users are added as collaborators; see
# connect_add_collaborator(). Grants are durable, so failures only warn, and
# usernames this process has already handled are skipped -- agents are
# typically constructed once per Shiny session, and the grant API calls
# shouldn't tax every session start.
share_trajectory_access <- function(share_with) {
  if (!is_connect_runtime()) {
    cli::cli_warn(c(
      "{.arg share_with} only applies when running on Posit Connect.",
      i = "Ignoring {.arg share_with}."
    ))
    return(invisible(NULL))
  }

  guid <- connect_content_guid()
  # Fold case before dropping duplicates: Connect matches usernames that way,
  # so c("ada", "ADA") is one user, and granting twice makes a second request
  # against a permissions snapshot that no longer reflects the first.
  share_with <- tolower(share_with)
  share_with <- share_with[!duplicated(share_with)]
  share_with <- share_with[
    !vapply(share_key(guid, share_with), exists, logical(1), envir = granted)
  ]
  if (length(share_with) == 0) {
    return(invisible(NULL))
  }

  tryCatch(
    {
      client <- connect_client()
      existing <- connect_collaborator_principals(client, guid)
      # Connect refuses some users outright, such as the content's owner or
      # an account that cannot publish, so one refusal must not cost the
      # users after it their grant.
      for (username in share_with) {
        tryCatch(
          {
            user_guid <- connect_user_guid(client, username)
            if (!user_guid %in% existing) {
              connect_add_collaborator(client, guid, user_guid)
              existing <- c(existing, user_guid)
            }
            assign(share_key(guid, username), TRUE, envir = granted)
          },
          error = function(err) {
            cli::cli_warn(c(
              "Could not share trajectory access with {.val {username}}.",
              i = conditionMessage(err)
            ))
          }
        )
      }
    },
    error = function(err) {
      cli::cli_warn(c(
        "Could not share trajectory access with {.arg share_with}.",
        i = conditionMessage(err)
      ))
    }
  )
  invisible(NULL)
}

granted <- new.env(parent = emptyenv())

share_key <- function(guid, username) {
  paste(guid, tolower(username))
}
