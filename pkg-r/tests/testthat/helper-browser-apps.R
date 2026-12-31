browser_test_app <- function(name) {
  normalizePath(test_path("apps", name), mustWork = TRUE)
}

skip_if_browser_tests_disabled <- function() {
  skip_if(
    identical(Sys.getenv("COMMONS_SKIP_BROWSER_TESTS"), "true"),
    "Browser tests are disabled for this test job."
  )
}

# The document's sandboxed frame runs in a target of its own. The browser's
# other pages, such as Chrome's New Tab page, can have frames too.
document_frame <- function(browser) {
  targets <- browser$Target$getTargets()$targetInfos
  frames <- Filter(function(t) identical(t$type, "iframe"), targets)
  urls <- vapply(frames, `[[`, character(1), "url")
  document <- which(urls == "about:srcdoc")
  if (length(document) != 1) {
    stop("Expected one document frame among: ", toString(urls))
  }
  chromote::ChromoteSession$new(
    parent = browser,
    targetId = frames[[document]]$targetId
  )
}
