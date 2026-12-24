test_that("a wide table scrolls by itself, not with the page", {
  skip_on_cran()
  skip_if_not_installed("chromote")
  skip_if_browser_tests_disabled()

  path <- withr::local_tempfile(fileext = ".html")
  wide <- as.data.frame(matrix("a long table cell", 2, 20))
  write_static_page("Wide", df_to_html(wide), path)

  browser <- chromote::ChromoteSession$new(width = 390, height = 800)
  withr::defer(browser$close())
  loaded <- browser$Page$loadEventFired(wait_ = FALSE)
  browser$Page$navigate(paste0("file://", normalizePath(path)), wait_ = FALSE)
  browser$wait_for(loaded)
  overflows <- function(selector) {
    script <- sprintf(
      "(e => e.scrollWidth > e.clientWidth)(document.querySelector('%s'))",
      selector
    )
    browser$Runtime$evaluate(script)$result$value
  }

  expect_true(overflows("table"))
  expect_false(overflows("html"))
})
