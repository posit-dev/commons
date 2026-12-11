# Sessions that carry the Connect session token header, for the tests of the
# turn span's asker.

# A plain session whose request holds `token`.
session_with_token <- function(token, user = NULL) {
  list(
    user = user,
    request = list(HTTP_POSIT_CONNECT_USER_SESSION_TOKEN = token)
  )
}

# A Shiny mock session whose request carries `token`. The mock cannot be given
# a request, so replace its binding. A module's scope forwards `request` to
# this session.
mock_session_with_token <- function(token, user, env = parent.frame()) {
  session <- shiny::MockShinySession$new()
  withr::defer(session$close(), envir = env)
  unlockBinding("request", session)
  makeActiveBinding(
    "request",
    function(value) list(HTTP_POSIT_CONNECT_USER_SESSION_TOKEN = token),
    session
  )
  session$user <- user
  session
}

# A token whose payload claims `guid` as the subject, without a signature.
token_for <- function(guid) {
  claims <- charToRaw(sprintf('{"sub":"%s"}', guid))
  payload <- chartr("+/", "-_", sub("=+$", "", jsonlite::base64_enc(claims)))
  paste("header", payload, "signature", sep = ".")
}
