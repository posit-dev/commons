artifact_slug <- function(expr) {
  cnd <- tryCatch(expr, commons_artifact_invalid = function(cnd) cnd)
  if (inherits(cnd, "commons_artifact_invalid")) cnd$slug else NULL
}

test_that("edits match the shared cases", {
  spec <- shared_fixture("artifact-edit")
  expect_gt(length(spec$edits), 0)

  for (case in spec$edits) {
    run <- function() {
      apply_artifact_edit(
        case$source,
        case$old_string,
        case$new_string,
        isTRUE(case$replace_all)
      )
    }
    if (is.null(case$error)) {
      expect_identical(run(), case$expected, info = case$name)
    } else {
      expect_identical(artifact_slug(run()), case$error, info = case$name)
    }
  }
})

test_that("documents are validated as the shared cases say", {
  spec <- shared_fixture("artifact-edit")
  expect_gt(length(spec$documents), 0)
  expect_identical(artifact_allowed_keys, unlist(spec$allowed_keys))

  for (case in spec$documents) {
    if (is.null(case$error)) {
      doc <- parse_artifact_document(case$source)
      expect_identical(doc$frontmatter, case$expected$frontmatter, info = case$name)
      expect_identical(doc$body, case$expected$body, info = case$name)
    } else {
      expect_identical(
        artifact_slug(parse_artifact_document(case$source)),
        case$error,
        info = case$name
      )
    }
  }
})

test_that("a streamed source splits as the shared cases say", {
  spec <- shared_fixture("artifact-edit")$streamed
  expect_gt(length(spec$undecided), 0)
  expect_gt(length(spec$decided), 0)
  for (prefix in spec$undecided) {
    expect_null(split_artifact_source(prefix, complete = FALSE), label = prefix)
  }
  for (case in spec$decided) {
    expect_identical(
      split_artifact_source(case$source, complete = case$complete),
      list(yaml = case$yaml, body = case$body),
      label = case$source
    )
  }
})

test_that("a document without frontmatter takes the tag's title", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  committed <- artifact_commit(store, "doc", "Sales by region", "Just prose.\n")
  wait_for_promise(committed$rendered)

  artifact <- artifact_get(store, "doc")
  expect_identical(artifact$title, "Sales by region")
  expect_match(
    read_utf8(file.path(artifact_latest_dir(artifact), "report.qmd")),
    "^---\ntitle: Sales by region\n---\n\nJust prose."
  )
})

test_that("frontmatter reads booleans as YAML 1.2 does", {
  doc <- parse_artifact_document("---\ntitle: Top\nsubtitle: On\n---\nBody.\n")
  expect_identical(doc$frontmatter$subtitle, "On")
})


test_that("a document's commons answers with tables and values", {
  commons <- commons(
    data_sources = list(sales_db = definitions_source()),
    semantic_layer = semantic_layer(count_measure_tool())
  )

  big <- resolve_artifact_input(
    commons,
    "metrics",
    list(metrics = "big_revenue", dimensions = "region")
  )
  expect_s3_class(big, "data.frame")
  expect_equal(big$big_revenue[big$region == "EMEA"], 1950)
  expect_equal(
    resolve_artifact_input(
      commons,
      "measure",
      list(name = "order_count", arguments = list(region = "EMEA"))
    ),
    3
  )
  expect_equal(
    resolve_artifact_input(
      commons,
      "run_sql",
      list(query = "SELECT COUNT(*) AS n FROM sales WHERE {{emea}}")
    )$n,
    sum(test_sales()$region == "EMEA")
  )
})

test_that("a document's calls take arguments as text or an object", {
  spec <- shared_fixture("artifact-arguments")
  expect_gt(length(spec$cases), 0)
  sales <- do.call(rbind, lapply(spec$sales, as.data.frame))
  dictionary <- withr::local_tempfile(fileext = ".yaml")
  writeLines(
    c(
      "name: retail sales",
      "tables:",
      "  - name: sales",
      "    description: One row per order line.",
      "    columns:",
      "      - name: revenue",
      "        type: number(quantity)",
      "      - name: region",
      "        type: string",
      "    definitions:",
      "      - name: total_revenue",
      "        description: Revenue over every order line.",
      "        expr: SUM(revenue)"
    ),
    dictionary
  )
  commons <- commons(
    data_sources = list(sales_db = data_source(sales = sales, dictionary = dictionary)),
    semantic_layer = semantic_layer(measure(
      "order_count",
      "Count a region's orders.",
      function(region) sum(sales$region == region),
      arguments = list(region = ellmer::type_string())
    ))
  )

  for (case in spec$cases) {
    if (isTRUE(case$refused)) {
      expect_error(
        resolve_artifact_input(commons, case$method, case$call),
        "arguments",
        info = case$name
      )
      next
    }
    value <- resolve_artifact_input(commons, case$method, case$call)
    if (is.data.frame(value)) {
      value <- value$total_revenue
    }
    expect_equal(value, case$value, info = case$name)
  }
})

test_that("a document's commons refuses other methods, objects, and plots", {
  skip_if_not_installed("ggplot2")
  commons <- commons(
    data_sources = list(sales_db = test_source()),
    semantic_layer = semantic_layer(measure(
      "revenue_plot",
      "A plot of revenue.",
      function() ggplot2::ggplot(test_sales(), ggplot2::aes(revenue)),
      arguments = list()
    ))
  )

  expect_error(
    resolve_artifact_input(commons, "describe", list(table = "sales")),
    "only"
  )
  expect_error(
    resolve_artifact_input(commons, "run_sql", list(query = quote(x))),
    "strings, numbers"
  )
  expect_error(
    resolve_artifact_input(commons, "measure", list(name = "revenue_plot")),
    "neither a table nor a value"
  )
  expect_error(
    resolve_artifact_input(commons, "run_sql", list(query = "DELETE FROM sales"))
  )
})

test_that("the saved document keeps its commons calls", {
  dir <- withr::local_tempdir()
  body <- "```{r}\nbig <- commons$metrics(\"big_revenue\")\n```\n"
  write_artifact_dir(dir, parse_artifact_document(paste0("---\ntitle: Big\n---\n\n", body)))

  expect_setequal(list.files(dir, recursive = TRUE), c("_quarto.yml", "report.qmd"))
  expect_match(
    read_utf8(file.path(dir, "report.qmd")),
    "big <- commons$metrics(\"big_revenue\")",
    fixed = TRUE
  )
})
test_that("documents split into pieces and units as the shared cases say", {
  spec <- shared_fixture("artifact-segment")
  expect_gt(length(spec$cases), 0)
  fill <- function(text) {
    text <- gsub("{{engine}}", "r", text, fixed = TRUE)
    text <- gsub("{{other}}", "python", text, fixed = TRUE)
    text <- gsub("{{other_inline}}", "{python}", text, fixed = TRUE)
    gsub("{{inline}}", "r", text, fixed = TRUE)
  }
  for (case in spec$cases) {
    pieces <- segment_artifact_body(fill(case$body), complete = case$complete)
    got <- lapply(pieces, function(piece) {
      out <- list(kind = piece$kind)
      if (piece$kind == "cell") {
        out$engine <- piece$engine
        out["label"] <- list(piece$label)
      }
      out$complete <- piece$complete
      out
    })
    want <- lapply(case$pieces, function(piece) {
      out <- list(kind = piece$kind)
      if (piece$kind == "cell") {
        out$engine <- fill(piece$engine)
        out["label"] <- list(piece$label)
      }
      out$complete <- piece$complete
      out
    })
    expect_identical(got, want, info = case$name)
    units <- lapply(artifact_units(pieces), function(u) {
      list(kind = u$kind, text = u$text)
    })
    want_units <- lapply(case$units, function(u) {
      list(kind = u$kind, text = fill(u$text))
    })
    expect_identical(units, want_units, info = case$name)
    if ("unclosed_cell" %in% names(case)) {
      want <- if (!is.null(case$unclosed_cell)) as.integer(case$unclosed_cell)
      expect_identical(artifact_unclosed_cell(pieces), want, info = case$name)
    }
  }
})

test_that("document HTML keeps and drops what the shared cases say", {
  spec <- shared_fixture("artifact-render")
  expect_gt(length(spec$fragments), 0)
  expect_gt(length(spec$tables), 0)
  expect_gt(length(spec$documents), 0)
  check <- function(html, case) {
    for (text in case$contains) {
      expect_true(grepl(tolower(text), tolower(html), fixed = TRUE), info = paste(case$name, text))
    }
    for (text in case$excludes) {
      expect_false(grepl(tolower(text), tolower(html), fixed = TRUE), info = paste(case$name, text))
    }
  }
  for (case in spec$fragments) {
    markdown <- if (isTRUE(case$divs)) convert_divs(case$markdown) else case$markdown
    check(markdown_fragment_html(markdown), case)
  }
  worker <- new.env()
  sys.source(system.file("worker", "worker.R", package = "commons"), envir = worker)
  for (case in spec$tables) {
    cells <- case$cells
    frame <- if (any(vapply(cells, is.list, logical(1)))) {
      data.frame(x = I(lapply(cells, unlist)))
    } else {
      data.frame(x = unlist(cells))
    }
    names(frame) <- case$header
    check(markdown_fragment_html(worker$worker_table_markdown(frame)), case)
  }
  for (case in spec$documents) {
    check(artifact_document_html("Probe", unlist(case$pieces)), case)
  }
})

test_that("row names that match once their line breaks fold still show every row", {
  worker <- new.env()
  sys.source(system.file("worker", "worker.R", package = "commons"), envir = worker)
  frame <- data.frame(v = c(10, 20), row.names = c("a\nb", "a b"))
  rows <- strsplit(worker$worker_table_markdown(frame), "\n")[[1]]
  expect_length(grep("^\\|a b +\\| +10\\|$", rows), 1)
  expect_length(grep("^\\|a b +\\| +20\\|$", rows), 1)
  expect_false(any(grepl("^\\|1 ", rows)))
  plain <- worker$worker_table_markdown(data.frame(v = 1:2))
  expect_false(grepl("|1  |", plain, fixed = TRUE))
})

test_that("adjacent cells share one code fold", {
  fold <- function(code) {
    markdown_fragment_html(paste0(
      "\n<details class=\"commons-code\"><summary>Code</summary>\n\n```r\n",
      code,
      "\n```\n\n</details>\n\n"
    ))
  }
  html <- merge_code_folds(c(
    fold("a <- 1"),
    fold("b <- c(\"</details>\", \"\\\\s\\n\\\\U\")"),
    paste0(fold("c"), "<p>out</p>\n"),
    fold("d"),
    "<p>prose</p>\n",
    fold("e")
  ))
  expect_length(html, 6)
  expect_length(gregexpr("<pre>", html[[1]], fixed = TRUE)[[1]], 3)
  expect_match(html[[1]], "&lt;/details&gt;&quot;, &quot;\\\\s\\n\\\\U&quot;", fixed = TRUE)
  expect_identical(html[[2]], "")
  expect_identical(html[[3]], "<p>out</p>\n")
  expect_identical(html[[4]], fold("d"))
  expect_identical(html[[6]], fold("e"))
})

test_that("an edit that breaks the frontmatter makes no version", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  wait_for_promise(
    artifact_commit(store, "doc", "Doc", "---\ntitle: Doc\n---\nBody.\n")$rendered
  )

  expect_error(
    artifact_edit(store, "doc", "title: Doc", "title: Doc\nfilters: [x.lua]"),
    "may only set"
  )
  expect_length(artifact_get(store, "doc")$versions, 1)
  expect_error(artifact_edit(store, "other", "a", "b"), "no document")
})

test_that("a restored document is running until it renders", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact_store_restore(store, list(
    doc = list(title = "Doc", sources = list("---\ntitle: Doc\n---\nBody.\n"))
  ))

  artifact <- artifact_get(store, "doc")
  expect_identical(artifact_select_event(artifact)$status, "running")

  wait_for_promise(artifact$rendered)
  expect_identical(artifact_select_event(artifact)$status, "ready")
})

test_that("restoring or clearing a conversation drops its artifacts", {
  agent <- test_agent()
  store <- agent$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event
  artifact_ensure(store, "doc")

  agent$set_turns(list())

  expect_length(ls(store$artifacts), 0)
  expect_identical(events[[length(events)]]$type, "reset")
})

# --- the live path ---------------------------------------------------------------

skip_if_no_sandbox <- function() {
  skip_on_cran()
  skip_if_not(
    identical(run_r_protection_mode(allow_guardrails = TRUE), "sandbox"),
    "This host can't sandbox document code."
  )
}

orders_agent <- function() {
  test_agent(
    semantic_layer = semantic_layer(
      measure(
        "orders",
        "All orders.",
        function() test_sales(),
        arguments = list()
      )
    )
  )
}

orders_document <- function(cell = "nrow(orders)") {
  paste0(
    "\n---\ntitle: Orders\n---\n\n",
    "```{r}\norders <- commons$measure(\"orders\")\n```\n\n",
    "There are `r ", cell, "` orders.\n\n",
    "```{r}\n#| label: by-region\ntable(orders$region)\nplot(orders$revenue)\n```\n"
  )
}

wait_until_ready <- function(store, id) {
  wait_for_promise(promises::promise(function(resolve, reject) {
    check <- function() {
      if (identical(store$artifacts[[id]]$status, "ready")) {
        resolve(TRUE)
      } else {
        later::later(check, 0.05)
      }
    }
    check()
  }))
}

test_that("a streamed document knits from its commons calls as it arrives", {
  skip_if_no_sandbox()
  agent <- orders_agent()
  store <- agent$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
  source <- paste0(
    "Here.\n<artifact id=\"orders\" title=\"Orders\">",
    orders_document(),
    "</artifact>\nDone."
  )
  starts <- seq(1, nchar(source), by = 20)
  out <- paste(
    vapply(substring(source, starts, starts + 19), scanner$feed, character(1)),
    collapse = ""
  )
  expect_match(out, "<commons-artifact-link artifact=\"orders\"", fixed = TRUE)

  wait_until_ready(store, "orders")
  html <- paste(artifact_get(store, "orders")$html, collapse = "\n")
  expect_match(html, "There are 6 orders.", fixed = TRUE)
  expect_match(html, "<img src=\"data:image/png;base64,", fixed = TRUE)
  expect_match(html, "<details class=\"commons-code\">", fixed = TRUE)
  types <- vapply(events, `[[`, character(1), "type")
  expect_identical(types[[1]], "open")
  expect_true(all(c("pieces", "version", "status") %in% types))

  result <- wait_for_promise(
    artifact_edit(store, "orders", "nrow(orders)", "nrow(orders) - 1")
  )
  expect_identical(result@value, "Saved version 2 of `orders`.")
  expect_match(
    paste(artifact_get(store, "orders")$html, collapse = ""),
    "There are 5 orders.",
    fixed = TRUE
  )
})

test_that("a prose edit reuses every code result", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  first <- artifact_commit(store, "orders", "Orders", orders_document())
  wait_for_promise(first$rendered)
  units <- artifact_get(store, "orders")$units

  wait_for_promise(artifact_edit(store, "orders", "There are", "We count"))

  artifact <- artifact_get(store, "orders")
  expect_identical(artifact$units, units)
  expect_match(paste(artifact$html, collapse = ""), "We count 6 orders.", fixed = TRUE)
})

test_that("errors stay in the document and are reported by cell", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  wait_for_promise(
    artifact_commit(store, "orders", "Orders", orders_document())$rendered
  )

  result <- wait_for_promise(
    artifact_edit(store, "orders", "table(orders$region)", "stop('boom')")
  )
  expect_match(result@value, "Cell 2 (`by-region`): boom", fixed = TRUE)
  expect_match(
    paste(artifact_get(store, "orders")$html, collapse = ""),
    "<div class=\"commons-cell-error\">",
    fixed = TRUE
  )
})

test_that("a cell whose commons call fails shows the error", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  committed <- artifact_commit(
    store,
    "doc",
    "Doc",
    paste0(
      "---\ntitle: Doc\n---\n\n",
      "```{r}\nx <- commons$measure(\"missing\")\n```\n\n",
      "```{r}\ncommons$describe(\"sales\")\n```\n\n",
      "```{r}\nnrow(commons$measure(\"orders\"))\n```\n"
    )
  )
  result <- wait_for_promise(committed$rendered)

  expect_length(result$errors, 2)
  expect_match(result$errors[[1]], "Cell 1: `commons$measure()` failed", fixed = TRUE)
  expect_match(paste(result$html, collapse = ""), "[1] 6", fixed = TRUE)
})

test_that("cells after one that times out still run", {
  skip_if_no_sandbox()
  withr::local_options(commons.run_r_timeout = 1)
  store <- orders_agent()$artifact_store()
  committed <- artifact_commit(
    store,
    "slow",
    "Slow",
    "---\ntitle: Slow\n---\n\n```{r}\nSys.sleep(30)\n```\n\n```{r}\n1 + 41\n```\n"
  )
  result <- wait_for_promise(committed$rendered)

  expect_length(result$errors, 1)
  expect_match(result$errors, "^Cell 1: ")
  expect_match(paste(result$html, collapse = ""), "[1] 42", fixed = TRUE)
})

test_that("a document's cells can't read the host's files", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  secret <- withr::local_tempfile(tmpdir = path.expand("~"))
  writeLines("secret", secret)

  committed <- artifact_commit(
    store,
    "probe",
    "Probe",
    sprintf(
      "---\ntitle: Probe\n---\n\n```{r}\nreadLines(%s)\n```\n",
      deparse(secret)
    )
  )
  result <- wait_for_promise(committed$rendered)
  expect_length(result$errors, 1)
  expect_no_match(paste(result$html, collapse = ""), "secret\"")
})

test_that("answering a commons call doesn't write through a planted symlink", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  target <- withr::local_tempfile(tmpdir = path.expand("~"))
  writeLines("untouched", target)
  source <- paste0(
    "---\ntitle: Probe\n---\n\n",
    "```{r}\n",
    "file.symlink(", deparse(target), ", file.path('.commons', ",
    "paste0(Sys.getpid(), '-1.rds.partial')))\n",
    "nrow(commons$measure('orders'))\n",
    "```\n"
  )

  result <- wait_for_promise(
    artifact_commit(store, "probe", "Probe", source)$rendered
  )

  expect_length(result$errors, 0)
  expect_match(paste(result$html, collapse = ""), "[1] 6", fixed = TRUE)
  expect_identical(readLines(target), "untouched")
})

test_that("embedding a figure respects the document's sandbox", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  secret <- withr::local_tempfile(tmpdir = path.expand("~"))
  writeLines("figure-sandbox-probe", secret)
  source <- paste0(
    "---\ntitle: Probe\n---\n\n",
    "```{r, echo=FALSE, results='asis'}\n",
    "path <- file.path(as.environment('commons:knit')$figs, 'probe.png')\n",
    "file.symlink(", deparse(secret), ", path)\n",
    "cat(paste0('![](', path, ')'))\n",
    "```\n"
  )

  result <- wait_for_promise(
    artifact_commit(store, "probe", "Probe", source)$rendered
  )

  expect_length(result$errors, 1)
  encoded <- jsonlite::base64_enc(charToRaw("figure-sandbox-probe\n"))
  expect_match(
    paste(result$html, collapse = ""), "class=\"commons-cell-error\"", fixed = TRUE
  )
  expect_false(grepl(encoded, paste(result$html, collapse = ""), fixed = TRUE))
  report <- read_utf8(file.path(
    artifact_latest_dir(artifact_get(store, "probe")), "report.html"
  ))
  expect_false(grepl(encoded, report, fixed = TRUE))
})

test_that("a plot directly after a cell's code shows as an image", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  source <- "---\ntitle: Plot\n---\n\n```{r}\nplot(1:3)\n```\n"

  result <- wait_for_promise(
    artifact_commit(store, "plot", "Plot", source)$rendered
  )

  html <- paste(result$html, collapse = "")
  expect_match(html, "<img src=\"data:image/png;base64,", fixed = TRUE)
  expect_false(grepl("![", html, fixed = TRUE))
})

test_that("a document's first plot becomes its link's thumbnail", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event
  source <- "---\ntitle: Plot\n---\n\nText.\n\n```{r}\n1 + 1\n```\n\n```{r}\nplot(1:3)\n```\n"

  wait_for_promise(artifact_commit(store, "plot", "Plot", source)$rendered)

  thumbnail <- artifact_get(store, "plot")$thumbnail
  expect_match(thumbnail, "^data:image/png;base64,[A-Za-z0-9+/=]+$")
  sent <- Filter(function(event) identical(event$type, "thumbnail"), events)
  expect_identical(sent[[length(sent)]]$src, thumbnail)
  expect_identical(artifact_select_event(artifact_get(store, "plot"))$thumbnail, thumbnail)

  wait_for_promise(artifact_edit(store, "plot", "plot(1:3)", "2 + 2"))
  expect_null(artifact_get(store, "plot")$thumbnail)
})

test_that("only an embedded PNG drawn by a cell is a thumbnail", {
  png <- "data:image/png;base64,iVBORw0KGgo="
  img <- function(src) sprintf("<p><img src=\"%s\" alt=\"\" /></p>", src)
  units <- list(
    list(kind = "markdown", html = img(png)),
    list(kind = "cell", html = img("https://example.com/plot.png")),
    list(kind = "cell", html = img("data:image/svg+xml;base64,PHN2Zz4=")),
    list(kind = "cell", status = "pending")
  )

  expect_null(artifact_thumbnail(units))
  expect_identical(
    artifact_thumbnail(c(units, list(list(kind = "cell", html = img(png))))),
    png
  )
})

test_that("a clone of the agent doesn't clear the original's documents", {
  agent <- orders_agent()
  store <- agent$artifact_store()
  events <- character()
  store$listener <- function(event) events <<- c(events, event$type)
  artifact_store_restore(
    store,
    list(orders = list(title = "Orders", sources = list(orders_document())))
  )

  clone <- agent$clone()
  clone$set_turns(list())

  expect_identical(agent$artifact_store(), store)
  expect_equal(names(artifact_store_values(store)), "orders")
  expect_length(events, 0)
  expect_false(identical(clone$artifact_store(), store))
  expect_length(artifact_store_values(clone$artifact_store()), 0)

  # Before the clone resets, it starts with the original's documents.
  expect_equal(names(artifact_store_values(agent$clone()$artifact_store())), "orders")
})

test_that("the first chat saves its documents and later chats save only new turns", {
  skip_if_no_sandbox()
  agent <- orders_agent()
  source <- paste0(
    "<artifact id=\"orders\" title=\"Orders\">",
    orders_document(),
    "</artifact>"
  )
  # Supply a response while exercising ellmer's parsing and chat.
  local_mocked_bindings(
    chat_perform = function(...) {
      httr2::response(
        status_code = 200,
        headers = list("content-type" = "application/json"),
        body = charToRaw(jsonlite::toJSON(list(
          content = list(list(type = "text", text = source)),
          stop_reason = "end_turn",
          usage = list(input_tokens = 0, output_tokens = 0)
        ), auto_unbox = TRUE))
      )
    },
    .package = "ellmer"
  )

  expect_length(agent$get_turns(), 0)
  for (version in 1:2) {
    expect_message(agent$chat("Write a report.", echo = "none"), "report.html")
    artifact <- artifact_get(agent$artifact_store(), "orders")
    expect_length(artifact$versions, version)
    expect_match(
      paste(artifact$html, collapse = ""),
      "There are 6 orders.",
      fixed = TRUE
    )
  }
})

test_that("clearing a closed stream cancels its render and its callbacks", {
  skip_if_no_sandbox()
  agent <- orders_agent()
  store <- agent$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event
  scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
  source <- "---\ntitle: Old\n---\n\n```{r}\nSys.sleep(2)\nstop('old render')\n```\n"
  scanner$feed(paste0("<artifact id=\"doc\" title=\"Old\">\n", source))
  run <- store$streams$doc
  scanner$feed("</artifact>")
  while (is.null(run$worker)) {
    later::run_now(0.01)
  }
  worker <- run$worker$rs
  expect_length(ls(store$streams), 0)

  agent$set_turns(list())
  expect_true(run$cancelled)
  expect_false(worker$is_alive())
  expect_length(ls(store$runs), 0)
  events <- list()
  scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
  scanner$feed(paste0(
    "<artifact id=\"doc\" title=\"New\">\n",
    "---\ntitle: New\n---\n\nNew document.\n</artifact>"
  ))
  wait_until_ready(store, "doc")
  wait_for_promise(run$tail)
  # Drain the finish and reminder callbacks chained after the last unit.
  later::run_now(0.1)

  pieces <- Filter(function(event) identical(event$type, "pieces"), events)
  html <- paste(vapply(
    pieces[[length(pieces)]]$pieces, `[[`, character(1), "html"
  ), collapse = "")
  expect_match(html, "New document.", fixed = TRUE)
  expect_identical(artifact_get(store, "doc")$title, "New")
  expect_length(store$reminders, 0)
  expect_length(ls(store$runs), 0)
  expect_match(
    read_utf8(file.path(
      artifact_latest_dir(artifact_get(store, "doc")), "report.qmd"
    )),
    "title: New",
    fixed = TRUE
  )
})

test_that("a finished document's unclosed cell is its error", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact <- new.env(parent = emptyenv())
  artifact$id <- "doc"
  artifact$title <- "Doc"
  run <- new_artifact_run(store, artifact)

  result <- wait_for_promise(
    artifact_run_finish(run, "---\ntitle: Doc\n---\n\nIntro.\n\n```{r}\nx <- 1\n")
  )

  expect_identical(result$errors, "Cell 1 has no closing fence, so it did not run.")
  expect_match(paste(result$html, collapse = ""), "commons-cell-error", fixed = TRUE)
})

test_that("editing a cell runs the units after it again", {
  skip_if_no_sandbox()
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact <- new.env(parent = emptyenv())
  artifact$id <- "doc"
  artifact$title <- "Doc"
  run <- new_artifact_run(store, artifact)
  withr::defer(artifact_run_close(run))
  first <- "---\ntitle: Doc\n---\n\n```{r}\nx <- 1\n```\n\nValue `r x`.\n"

  wait_for_promise(artifact_run_finish(run, first))
  result <- wait_for_promise(
    artifact_run_finish(run, sub("x <- 1", "x <- 2", first, fixed = TRUE))
  )

  expect_length(result$errors, 0)
  expect_match(paste(result$html, collapse = ""), "Value 2.", fixed = TRUE)
})

test_that("clearing a conversation also cancels an edit's render", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  wait_for_promise(artifact_commit(
    store, "doc", "Doc", "---\ntitle: Doc\n---\n\nOriginal.\n"
  )$rendered)
  edited <- artifact_edit(store, "doc", "Original.", "Revised.")
  run <- store$runs[[ls(store$runs)[[1]]]]
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  artifact_store_reset(store)
  result <- wait_for_promise(edited)

  expect_true(run$cancelled)
  expect_length(ls(store$runs), 0)
  expect_null(artifact_get(store, "doc"))
  expect_identical(vapply(events, `[[`, character(1), "type"), "reset")
  expect_false(dir.exists(file.path(store$root, "doc", "v2")))
  expect_identical(
    result@value, "The conversation was cleared before the edit finished."
  )
})

test_that("outside Shiny, a call's documents are knitted and reported", {
  skip_if_no_sandbox()
  agent <- orders_agent()
  turns <- list(
    ellmer::AssistantTurn(list(ellmer::ContentText(paste0(
      "<artifact id=\"orders\" title=\"Orders\">",
      orders_document(),
      "</artifact>"
    )))),
    ellmer::UserTurn(list(ellmer::ContentText("A tool result."))),
    ellmer::AssistantTurn(list(ellmer::ContentText("Done.")))
  )

  expect_message(
    save_turn_artifacts(agent$artifact_store(), turns),
    "report.html"
  )
  expect_match(
    paste(artifact_get(agent$artifact_store(), "orders")$html, collapse = ""),
    "There are 6 orders.",
    fixed = TRUE
  )
})

test_that("outside Shiny, a document that isn't saved is reported", {
  for (case in shared_fixture("artifact-dropped")$cases) {
    store <- new_artifact_store(resolve_input = function(method, args) NULL)
    turn <- ellmer::AssistantTurn(list(ellmer::ContentText(case$reply)))

    expect_warning(save_turn_artifacts(store, list(turn)), "not saved")
    expect_length(store$reminders, 1)
    expect_match(store$reminders, case$reminder, fixed = TRUE, info = case$name)
  }
})

test_that("outside Shiny, each version is reported by its own file", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  tag <- "<artifact id=\"notes\" title=\"Notes\">\nHello.\n</artifact>"
  turn <- ellmer::AssistantTurn(list(ellmer::ContentText(paste0(tag, "\n\n", tag))))

  messages <- testthat::capture_messages(save_turn_artifacts(store, list(turn)))

  expect_length(messages, 2)
  expect_match(gsub("\\s", "", messages[[1]]), "notes/v1/report.html", fixed = TRUE)
  expect_match(gsub("\\s", "", messages[[2]]), "notes/v2/report.html", fixed = TRUE)
})

test_that("outside Shiny, a document that can't be written is reported", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  dir.create(store$root)
  file.create(file.path(store$root, "notes"))
  turn <- ellmer::AssistantTurn(list(ellmer::ContentText(
    "<artifact id=\"notes\" title=\"Notes\">\nHello.\n</artifact>"
  )))

  # No report exists to point to.
  expect_no_message(
    expect_warning(save_turn_artifacts(store, list(turn)), "could not be written")
  )
  # The model can't fix the disk.
  expect_length(store$reminders, 0)
})

# --- restored conversations ------------------------------------------------------

prose_store <- function() {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  wait_for_promise(artifact_commit(store, "doc", "Doc", "First.\n")$rendered)
  wait_for_promise(artifact_edit(store, "doc", "First.", "Second."))
  store
}

test_that("saved turns show each document tag as a link to the document", {
  store <- prose_store()
  text <- "Here.\n<artifact id=\"doc\" title=\"Doc\">First.\n</artifact>\nDone."
  turns <- list(
    ellmer::UserTurn(list(ellmer::ContentText("Write it."))),
    ellmer::AssistantTurn(list(
      ellmer::ContentText(text),
      ellmer::ContentText("No markup here.")
    ))
  )

  projected <- project_turns_display(turns, 1L, list(), store)
  contents <- projected[[2]]@contents
  expect_true(S7::S7_inherits(contents[[1]], ContentProjectedText))
  expect_identical(contents[[1]]@text, text)
  expect_match(shinychat::contents_shinychat(contents[[1]]), "<commons-artifact-link artifact=\"doc\"", fixed = TRUE)
  expect_no_match(shinychat::contents_shinychat(contents[[1]]), "<artifact ", fixed = TRUE)
  expect_identical(class(contents[[2]])[[1]], "ellmer::ContentText")
  expect_identical(projected[[1]], turns[[1]])

  replayed <- ellmer::contents_replay(ellmer::contents_record(projected[[2]]))
  expect_identical(replayed@contents[[1]]@display, contents[[1]]@display)
})

test_that("a restored id that could leave the store's root is skipped", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  entry <- list(title = "T", sources = list("Body.\n"))
  values <- list(entry, entry, entry, entry)
  names(values) <- c("/tmp/escape", "../escape", "Doc", "doc")

  artifact_store_restore(store, values)

  expect_identical(ls(store$pending), "doc")
})

test_that("a restored document renders when it's first needed", {
  values <- artifact_store_values(prose_store())
  expect_identical(values$doc$title, "Doc")

  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact_store_restore(store, jsonlite::fromJSON(jsonlite::toJSON(values)))
  expect_length(ls(store$artifacts), 0)
  expect_identical(artifact_store_values(store), values)

  artifact <- artifact_get(store, "doc")
  wait_until_ready(store, "doc")
  expect_length(artifact$versions, 2)
  expect_match(paste(artifact$html, collapse = ""), "Second.", fixed = TRUE)
  expect_true(file.exists(file.path(artifact_latest_dir(artifact), "report.qmd")))
})

test_that("a restored document's link shows the thumbnail it was saved with", {
  png <- "data:image/png;base64,iVBORw0KGgo="
  values <- list(
    doc = list(
      title = "Doc",
      sources = list("---\ntitle: Doc\n---\nBody.\n"),
      thumbnail = png
    )
  )
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  # As shinychat saves and reads app values.
  artifact_store_restore(
    store,
    jsonlite::fromJSON(jsonlite::toJSON(values, auto_unbox = TRUE), simplifyVector = FALSE)
  )

  expect_identical(events, list(list(type = "thumbnail", id = "doc", src = png)))
  expect_identical(artifact_store_values(store), values)
  artifact <- artifact_get(store, "doc")
  expect_identical(artifact_select_event(artifact)$thumbnail, png)
  wait_for_promise(artifact$rendered)
})

test_that("documents restored from turns take a thumbnail saved from the same version", {
  png <- "data:image/png;base64,iVBORw0KGgo="
  agent <- test_agent()
  store <- agent$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  # As shinychat restores a conversation: its turns, then its saved values.
  agent$set_turns(list(
    ellmer::UserTurn(list(ellmer::ContentText("Write them."))),
    ellmer::AssistantTurn(list(ellmer::ContentText(paste0(
      "<artifact id=\"doc\" title=\"Doc\">\nFirst.\n</artifact>\n",
      "<artifact id=\"other\" title=\"Other\">\nRewritten.\n</artifact>"
    ))))
  ))
  artifact_store_restore(store, list(
    doc = list(title = "Doc", sources = list("\nFirst.\n"), thumbnail = png),
    other = list(title = "Other", sources = list("\nOriginal.\n"), thumbnail = png),
    bad = list(title = "Bad", sources = list("\nBad.\n"), thumbnail = "https://example.com/x.png")
  ))

  thumbnails <- Filter(function(event) identical(event$type, "thumbnail"), events)
  expect_identical(thumbnails, list(list(type = "thumbnail", id = "doc", src = png)))
  values <- artifact_store_values(store)
  expect_identical(values$doc$thumbnail, png)
  expect_identical(values$other$sources, list("\nRewritten.\n"))
  expect_null(values$other$thumbnail)
  expect_null(values$bad$thumbnail)
})

test_that("keeping some turns keeps the documents they wrote, as of then", {
  edit <- ellmer::ContentToolRequest(
    id = "call-1",
    name = "edit_artifact",
    arguments = list(id = "doc", old_string = "First.", new_string = "Second.")
  )
  assistant <- function(...) ellmer::AssistantTurn(list(...))
  user <- function(...) ellmer::UserTurn(list(...))
  text <- ellmer::ContentText
  turns <- list(
    user(text("Write it.")),
    assistant(text("<artifact id=\"doc\" title=\"Doc\">\nFirst.\n</artifact>"), edit),
    user(ellmer::ContentToolResult("Saved version 2 of `doc`.", request = edit)),
    assistant(text("Done.")),
    user(text("Rewrite it, and add another.")),
    assistant(text(paste0(
      "<artifact id=\"doc\" title=\"Doc\">\nThird.\n</artifact>\n",
      "<artifact id=\"other\" title=\"Other\">\nOther.\n</artifact>"
    )))
  )
  agent <- test_agent()

  agent$set_turns(turns)
  values <- artifact_store_values(agent$artifact_store())
  expect_named(values, c("doc", "other"), ignore.order = TRUE)
  expect_length(values$doc$sources, 3)

  # As when the user edits their second message.
  agent$set_turns(turns[1:4])
  store <- agent$artifact_store()
  expect_named(artifact_store_values(store), "doc")
  artifact <- artifact_get(store, "doc")
  wait_until_ready(store, "doc")
  expect_length(artifact$versions, 2)
  expect_match(paste(artifact$html, collapse = ""), "Second.", fixed = TRUE)
})

test_that("a rejected tag or failed edit adds no version on replay", {
  edit <- ellmer::ContentToolRequest(
    id = "call-1",
    name = "edit_artifact",
    arguments = list(id = "doc", old_string = "Missing.", new_string = "x")
  )
  turns <- list(
    ellmer::AssistantTurn(list(
      ellmer::ContentText(paste0(
        "<artifact id=\"doc\" title=\"Doc\">\nFirst.\n</artifact>\n",
        "<artifact id=\"doc\" title=\"Doc\">\n---\nengine: knitr\n---\n\nHi.\n</artifact>"
      )),
      edit
    )),
    ellmer::UserTurn(list(
      ellmer::ContentToolResult(error = "`old_string` was not found.", request = edit)
    ))
  )

  values <- artifact_turns_values(turns)
  expect_identical(values$doc$sources, list("\nFirst.\n"))
})

test_that("a restored document can be edited or rewritten before it's opened", {
  values <- artifact_store_values(prose_store())

  edited <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact_store_restore(edited, values)
  result <- wait_for_promise(artifact_edit(edited, "doc", "Second.", "Third."))
  expect_identical(result@value, "Saved version 3 of `doc`.")

  rewritten <- new_artifact_store(resolve_input = function(method, args) NULL)
  artifact_store_restore(rewritten, values)
  committed <- artifact_commit(rewritten, "doc", "Doc", "Fresh.\n")
  wait_for_promise(committed$rendered)
  expect_identical(committed$version, 3L)
  expect_length(ls(rewritten$pending), 0)
})

test_that("a document is headed by its title, never its id", {
  cases <- shared_fixture("artifact-title")$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    store <- new_artifact_store(resolve_input = function(method, args) NULL)
    scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
    heading <- sprintf("<h1>%s</h1>", case$title)

    scanner$feed(case$reply)
    run <- store$streams[[case$id]]
    artifact_run_update(run, run$source)
    expect_match(paste(run$sent, collapse = ""), heading, fixed = TRUE, info = case$name)

    scanner$feed("</artifact>")
    wait_until_ready(store, case$id)
    html <- paste(artifact_get(store, case$id)$html, collapse = "")
    expect_match(html, heading, fixed = TRUE, info = case$name)
  }
})

test_that("a restored document survives a dropped rewrite", {
  spec <- shared_fixture("artifact-dropped")
  values <- list(notes = list(title = "Notes", sources = list(spec$saved)))
  for (case in spec$cases) {
    store <- new_artifact_store(resolve_input = function(method, args) NULL)
    artifact_store_restore(store, values)
    scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
    scanner$feed(case$reply)
    scanner$finish()

    expect_match(store$reminders, case$reminder, fixed = TRUE, info = case$name)
    expect_identical(artifact_store_values(store), values)
    artifact <- artifact_get(store, "notes")
    wait_until_ready(store, "notes")
    expect_match(paste(artifact$html, collapse = ""), "Saved.", fixed = TRUE)
  }
})

test_that("a streamed reply's turn keeps its text and shows the link", {
  chunks <- c(
    "I wrote it.\n\n<artifact id=\"doc\" title=\"Doc\">Just ",
    "prose.\n</artifact>\n\nDone."
  )
  raw <- paste0(chunks, collapse = "")
  local_mocked_bindings(
    chat_perform = function(...) {
      coro::async_generator(function() {
        for (chunk in chunks) yield(list(text = chunk))
        coro::exhausted()
      })()
    },
    stream_merge_chunks = function(provider, result, chunk) chunk,
    stream_content_with_turns = function(provider, event, completion = NULL, turns = list()) {
      list(ellmer::ContentText(event$text))
    },
    value_finish_reason = function(provider, result) "stop",
    value_turn_with_turns = function(provider, model, result, has_type = FALSE, turns = list()) {
      ellmer::AssistantTurn(list(ellmer::ContentText(raw)), tokens = c(0, 0, 0), cost = 0)
    },
    .package = "ellmer"
  )
  agent <- test_agent()

  wait_for_promise(coro::async_collect(agent$stream_async("Write it.")))

  turns <- agent$get_turns()
  content <- turns[[length(turns)]]@contents[[1]]
  expect_true(S7::S7_inherits(content, ContentProjectedText))
  expect_identical(content@text, raw)
  expect_match(content@display, "<commons-artifact-link artifact=\"doc\"", fixed = TRUE)
  expect_length(artifact_get(agent$artifact_store(), "doc")$versions, 1)
})

# --- hidden follow-ups -----------------------------------------------------------

# Answers each request with the next of `responses`, repeating the last, while
# exercising ellmer's streaming and turn handling. `on_reply(n)` runs as the
# nth reply finishes. Returns a count of requests.
local_scripted_stream <- function(responses, on_reply = NULL, env = parent.frame()) {
  calls <- 0L
  current <- function() responses[[min(calls, length(responses))]]
  local_mocked_bindings(
    chat_perform = function(...) {
      calls <<- calls + 1L
      text <- current()
      coro::async_generator(function() {
        yield(list(text = text))
        coro::exhausted()
      })()
    },
    stream_merge_chunks = function(provider, result, chunk) chunk,
    stream_content_with_turns = function(provider, event, completion = NULL, turns = list()) {
      list(ellmer::ContentText(event$text))
    },
    value_finish_reason = function(provider, result) "stop",
    value_turn_with_turns = function(provider, model, result, has_type = FALSE, turns = list()) {
      if (!is.null(on_reply)) on_reply(calls)
      ellmer::AssistantTurn(list(ellmer::ContentText(current())), tokens = c(0, 0, 0), cost = 0)
    },
    .package = "ellmer",
    .env = env
  )
  function() calls
}

stream_text <- function(agent, input) {
  chunks <- wait_for_promise(coro::async_collect(
    agent$stream_async(input, stream = "content")
  ))
  texts <- Filter(function(x) S7::S7_inherits(x, ellmer::ContentText), chunks)
  paste(vapply(texts, function(x) x@text, character(1)), collapse = "")
}

test_that("a document that fails to render is fixed in the same response", {
  skip_if_no_sandbox()
  calls <- local_scripted_stream(list(
    "Here.\n<artifact id=\"doc\" title=\"Doc\">\n```{r}\nstop('boom')\n```\n</artifact>",
    "Fixed it."
  ))
  agent <- orders_agent()

  text <- stream_text(agent, "Write it.")

  expect_identical(calls(), 2L)
  expect_match(text, "Here.", fixed = TRUE)
  expect_match(text, "\n\nFixed it.", fixed = TRUE)
  turns <- agent$get_turns()
  expect_length(turns, 4)
  hidden <- turns[[3]]@contents
  expect_true(all(vapply(hidden, S7::S7_inherits, logical(1), class = ContentTurnReminder)))
  expect_match(
    hidden[[length(hidden)]]@text,
    "^<system-instruction>Version 1 of the document `doc` ran with errors"
  )
  messages <- shinychat::contents_shinychat(agent)
  expect_identical(
    vapply(messages, `[[`, character(1), "role"),
    c("user", "assistant")
  )
  expect_length(agent$artifact_store()$reminders, 0)
})

rejected_document <- "<artifact id=\"doc\" title=\"Doc\">\n---\nengine: knitr\n---\n\nHi.\n</artifact>"

test_that("a response stops following up after the limit", {
  calls <- local_scripted_stream(list(rejected_document))
  agent <- test_agent()

  stream_text(agent, "Write it.")

  expect_identical(calls(), 1L + artifact_followup_limit)
  # What the last attempt left waits for the user's next message.
  expect_length(agent$artifact_store()$reminders, 1)
})

test_that("a cancelled response doesn't follow up", {
  controller <- ellmer::stream_controller()
  calls <- local_scripted_stream(
    list(rejected_document, "Fixed it."),
    on_reply = function(n) controller$cancel()
  )
  agent <- test_agent()

  wait_for_promise(coro::async_collect(
    agent$stream_async("Write it.", controller = controller)
  ))

  expect_identical(calls(), 1L)
})

test_that("stopping a response doesn't wait for documents to render", {
  controller <- ellmer::stream_controller()
  rendering <- promises::promise(function(resolve, reject) NULL)
  later::later(function() controller$cancel(), 0.2)

  start <- Sys.time()
  wait_for_promise(unless_cancelled(rendering, controller, interval = 0.05))
  expect_lt(as.numeric(Sys.time() - start, units = "secs"), 2)
})

test_that("a provider error mid-document stops the document's run", {
  local_mocked_bindings(
    chat_perform = function(...) {
      coro::async_generator(function() {
        yield(list(text = "<artifact id=\"doc\" title=\"Doc\">\nHalf a"))
        stop("connection reset")
      })()
    },
    stream_merge_chunks = function(provider, result, chunk) chunk,
    stream_content_with_turns = function(provider, event, completion = NULL, turns = list()) {
      list(ellmer::ContentText(event$text))
    },
    .package = "ellmer"
  )
  agent <- test_agent()
  store <- agent$artifact_store()
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  result <- wait_for_promise(coro::async_collect(agent$stream_async("Write it.")))
  expect_identical(result$error, "connection reset")

  expect_length(ls(store$streams), 0)
  expect_length(ls(store$runs), 0)
  last <- events[[length(events)]]
  expect_identical(last$type, "error")
  expect_identical(last$reason, "unclosed")
})

test_that("a streaming document re-segments at most once per interval", {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event
  scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))

  scanner$feed("<artifact id=\"doc\" title=\"Doc\">\n")
  for (i in 1:50) scanner$feed(sprintf("Paragraph %d.\n\n", i))
  pieces <- Filter(function(event) identical(event$type, "pieces"), events)
  expect_lt(length(pieces), 5)

  scanner$feed("</artifact>")
  wait_for_promise(artifact_store_settled(store))
  expect_match(paste(store$artifacts$doc$html, collapse = ""), "Paragraph 50.", fixed = TRUE)
})

test_that("a hidden follow-up doesn't count as a new user message", {
  turn <- ellmer::UserTurn(list(ContentTurnReminder(text = "<system-instruction>Fix it.</system-instruction>")))
  expect_false(turn_has_user_message(turn))
  expect_true(is_internal_turn(turn))
})

test_that("outside Shiny, a call follows up too and returns the fix", {
  calls <- 0L
  local_mocked_bindings(
    chat_perform = function(...) {
      calls <<- calls + 1L
      text <- if (calls == 1L) rejected_document else "Fixed it."
      httr2::response(
        status_code = 200,
        headers = list("content-type" = "application/json"),
        body = charToRaw(jsonlite::toJSON(list(
          content = list(list(type = "text", text = text)),
          stop_reason = "end_turn",
          usage = list(input_tokens = 0, output_tokens = 0)
        ), auto_unbox = TRUE))
      )
    },
    .package = "ellmer"
  )
  agent <- test_agent()

  expect_warning(
    result <- agent$chat("Write it.", echo = "none"),
    "was not saved"
  )

  expect_identical(calls, 2L)
  expect_identical(as.character(result), "Fixed it.")
  expect_length(agent$get_turns(), 4)
  expect_length(agent$artifact_store()$reminders, 0)
})

test_that("an earlier version still rendering doesn't overwrite the view", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  wait_for_promise(artifact_commit(store, "doc", "Doc", "```{r}\n'one'\n```\n")$rendered)
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  # As when a reply makes two edits at once: the slower version finishes last.
  slow <- artifact_edit(store, "doc", "'one'", "Sys.sleep(1.5); 'two'")
  fast <- artifact_edit(store, "doc", "Sys.sleep(1.5); 'two'", "'three'")
  wait_for_promise(promises::promise_all(slow, fast))

  pieces <- list()
  for (event in events) {
    if (identical(event$type, "pieces")) {
      for (piece in event$pieces) pieces[[piece$index + 1L]] <- piece$html
      length(pieces) <- event$count
    }
  }
  shown <- paste(unlist(pieces), collapse = "")
  expect_match(shown, "three", fixed = TRUE)
  expect_no_match(shown, "two", fixed = TRUE)
  statuses <- Filter(function(event) identical(event$type, "status"), events)
  expect_identical(statuses[[length(statuses)]]$status, "ready")
})

test_that("an earlier version finishing during a rewrite leaves the view to it", {
  skip_if_no_sandbox()
  store <- orders_agent()$artifact_store()
  scanner <- citation_scanner(on_artifact = artifact_scan_handler(store))
  scanner$feed(paste0(
    "<artifact id=\"doc\" title=\"Doc\">\n",
    "```{r}\nSys.sleep(1); 'one'\n```\n</artifact>\n"
  ))
  first <- store$settling[[1]]
  scanner$feed("<artifact id=\"doc\" title=\"Doc\">\nRewriting")
  events <- list()
  store$listener <- function(event) events[[length(events) + 1L]] <<- event

  wait_for_promise(first)

  types <- vapply(events, `[[`, character(1), "type")
  expect_false(any(c("status", "thumbnail", "pieces") %in% types))
  expect_match(paste(store$artifacts$doc$html, collapse = ""), "one", fixed = TRUE)

  scanner$feed(" the document.\n</artifact>")
  wait_for_promise(artifact_store_settled(store))
  expect_match(paste(store$artifacts$doc$html, collapse = ""), "Rewriting", fixed = TRUE)
  statuses <- Filter(function(event) identical(event$type, "status"), events)
  expect_identical(statuses[[length(statuses)]]$status, "ready")
})

test_that("reopening a document that failed before rendering shows why", {
  artifact <- new.env(parent = emptyenv())
  artifact$id <- "doc"
  artifact$title <- "Doc"
  artifact$status <- "ready"
  artifact$html <- character()
  artifact$errors <- "The worker didn't start."

  expect_identical(artifact_select_event(artifact)$error, "The worker didn't start.")

  artifact$html <- "<p>Shown.</p>"
  expect_identical(artifact_select_event(artifact)$error, "")
})

# --- the drawer ------------------------------------------------------------------

# What the page shows after the store's events, applied as
# `commons-artifact.js` does.
drawer_view <- function() {
  view <- new.env(parent = emptyenv())
  view$on_view <- NULL
  view$documents <- list()
  view$sent <- character()
  view$apply <- function(event) {
    type <- event$type
    view$sent <- c(view$sent, type)
    doc <- view$documents[[event$id]] %||% list(pieces = character())
    doc$title <- event$title %||% doc$title
    if (type %in% c("open", "version", "select")) {
      view$on_view <- event$id
    }
    if (type %in% c("open", "version", "refresh")) {
      doc$dropped <- NULL
    }
    if (type %in% c("open", "version", "status", "select", "refresh", "rejected")) {
      doc$notice <- if (nzchar(event$error %||% "")) event$error
    }
    if (type %in% c("open", "select", "refresh")) {
      doc$pieces <- character()
    }
    if (type == "error") {
      doc$dropped <- event$reason
    }
    doc$status <- switch(
      type,
      open = "writing",
      version = "running",
      rejected = ,
      error = if (identical(doc$status, "writing")) "failed" else doc$status,
      event$status %||% doc$status
    )
    for (piece in event$pieces) {
      doc$pieces[[piece$index + 1L]] <- piece$html
    }
    if (!is.null(event$count)) {
      length(doc$pieces) <- event$count
    }
    view$documents[[event$id]] <- doc
  }
  view
}

expect_drawer_view <- function(view, store, expected, result, info) {
  doc <- view$documents$notes
  text <- paste(doc$pieces, collapse = "")
  has <- function(parts) {
    vapply(parts, grepl, logical(1), x = text, fixed = TRUE)
  }
  expect_true(all(has(unlist(expected$shows))), info = info)
  expect_false(any(has(unlist(expected$hides))), info = info)
  for (key in intersect(c("title", "status", "dropped"), names(expected))) {
    expect_identical(doc[[key]], expected[[key]], info = paste(info, key))
  }
  if (!is.null(expected$on_view)) {
    expect_identical(view$on_view, expected$on_view, info = info)
  }
  if ("notice" %in% names(expected)) {
    if (is.null(expected$notice)) {
      expect_null(doc$notice, info = info)
    } else {
      for (part in expected$notice) {
        expect_match(doc$notice %||% "", part, fixed = TRUE, info = info)
      }
    }
  }
  for (part in expected$result) {
    expect_match(result, part, fixed = TRUE, info = info)
  }
  if (!is.null(expected$saved)) {
    expect_identical(
      !is.null(artifact_get(store, "notes")),
      expected$saved,
      info = info
    )
  }
  if (identical(doc$status, "ready")) {
    html <- paste(store$artifacts$notes$html, collapse = "")
    expect_identical(text, html, info = info)
  }
  if ("sent" %in% names(expected)) {
    expect_identical(view$sent, as.character(unlist(expected$sent)), info = info)
  }
  if (!is.null(expected$reminder)) {
    expect_match(
      paste(store$reminders, collapse = "\n"),
      expected$reminder,
      fixed = TRUE,
      info = info
    )
  }
  view$sent <- character()
}

run_drawer_case <- function(case) {
  store <- new_artifact_store(resolve_input = function(method, args) NULL)
  view <- drawer_view()
  store$listener <- view$apply
  scan <- artifact_scan_handler(store)
  result <- NULL
  # A file where the document's directory should go makes every write fail.
  blocked <- file.path(store$root, "notes")
  slow_cell <- "```{r}\nSys.sleep(1.5)\n6 * 7\n```"

  for (step in case$steps) {
    switch(
      names(step)[[1]],
      restored = artifact_store_restore(
        store,
        list(notes = list(title = "Notes", sources = list(step$restored)))
      ),
      save = {
        source <- sub("{{slow_cell}}", slow_cell, step$save, fixed = TRUE)
        saved <- artifact_commit(store, step$id %||% "notes", "Notes", source)
        if (step$wait %||% TRUE) wait_for_promise(saved$rendered)
      },
      scan = {
        scan(step$scan)
        run <- store$streams[[step$scan$id]]
        if (step$scan$type == "delta") artifact_run_update(run, run$source)
      },
      edit = {
        edit <- function() {
          artifact_edit(store, "notes", step$edit[[1]], step$edit[[2]])
        }
        if (isTRUE(step$refused)) {
          expect_error(edit(), "not saved", info = case$name)
        } else {
          # A rejected promise's reason comes back as a list.
          edited <- wait_for_promise(edit())
          result <- if (is.list(edited)) edited$error else edited@value
        }
      },
      link = view$apply(artifact_select_event(
        artifact_get(store, step$link),
        artifact_streaming_run(store, step$link)
      )),
      unwritable = if (step$unwritable) {
        dir.create(store$root, showWarnings = FALSE)
        file.create(blocked)
      } else {
        file.remove(blocked)
      },
      settle = wait_for_promise(artifact_store_rendered(store)),
      expect = expect_drawer_view(view, store, step$expect, result, case$name)
    )
  }
}

test_that("the drawer follows a document's versions as the shared cases say", {
  cases <- Filter(
    function(case) !isTRUE(case$runs_code),
    shared_fixture("artifact-view")$cases
  )
  expect_gt(length(cases), 0)
  for (case in cases) run_drawer_case(case)
})

test_that("the drawer follows a document whose code is still running", {
  skip_if_no_sandbox()
  cases <- Filter(
    function(case) isTRUE(case$runs_code),
    shared_fixture("artifact-view")$cases
  )
  expect_gt(length(cases), 0)
  for (case in cases) run_drawer_case(case)
})

test_that("a refused rewrite of a version that did not render shows both reasons", {
  artifact <- new.env(parent = emptyenv())
  artifact$html <- character()
  artifact$errors <- "The worker didn't start."
  artifact$notice <- "The rewrite was refused."

  expect_identical(
    artifact_failure(artifact),
    "The worker didn't start. The rewrite was refused."
  )
})

# The messages a page gets from an agent's drawer while `run(store, session)`
# makes its documents change.
drawer_messages <- function(run) {
  messages <- list()
  session <- shiny::MockShinySession$new()
  unlockBinding("sendCustomMessage", session)
  session$sendCustomMessage <- function(type, message) {
    messages[[length(messages) + 1L]] <<- message
  }
  agent <- test_agent()
  shiny::testServer(
    function(input, output, session) artifact_drawer_server("chat", agent),
    run(agent$artifact_store(), session),
    session = session
  )
  messages
}

drawer_actions <- function(messages) {
  drop_nulls(lapply(messages, `[[`, "action"))
}

test_that("the drawer's title goes back to the saved version's without opening it", {
  rewrite <- function(store) {
    scan <- artifact_scan_handler(store)
    scan(list(type = "open", id = "notes", title = "Draft"))
    scan(list(type = "delta", id = "notes", text = "Bye.\n\n"))
    scan
  }
  drop <- list(type = "error", id = "notes", reason = "unclosed")
  save <- function(store, id, title) {
    wait_for_promise(artifact_commit(store, id, title, "Hello.\n")$rendered)
  }

  actions <- drawer_actions(drawer_messages(function(store, session) {
    save(store, "notes", "Notes")
    rewrite(store)(drop)
  }))
  # An update leaves a drawer the user has closed as it is.
  expect_identical(
    vapply(actions, `[[`, character(1), "type"),
    c("drawer_show", "drawer_show", "drawer_update")
  )
  expect_identical(actions[[3]]$title, "Notes")

  # Another document's title stays when it is the one on view.
  actions <- drawer_actions(drawer_messages(function(store, session) {
    save(store, "notes", "Notes")
    scan <- rewrite(store)
    save(store, "other", "Other")
    scan(drop)
  }))
  expect_identical(
    vapply(actions, `[[`, character(1), "title"),
    c("Notes", "Draft", "Other")
  )
})

test_that("a document's link opens the rewrite that is streaming", {
  messages <- drawer_messages(function(store, session) {
    wait_for_promise(artifact_commit(store, "notes", "Notes", "Hello.\n")$rendered)
    scan <- artifact_scan_handler(store)
    scan(list(type = "open", id = "notes", title = "Draft"))
    scan(list(type = "delta", id = "notes", text = "Bye.\n\n"))
    session$setInputs(chat_artifact_open = list(artifact = "notes"))
  })

  # The drawer opens before the view inside it is filled.
  last <- utils::tail(messages, 2)
  expect_identical(last[[1]]$action$type, "drawer_show")
  expect_identical(last[[1]]$action$title, "Draft")
  expect_identical(last[[2]]$type, "select")
  html <- paste(vapply(last[[2]]$pieces, `[[`, character(1), "html"), collapse = "")
  expect_match(html, "Bye.", fixed = TRUE)
  expect_no_match(html, "Hello.", fixed = TRUE)
})
