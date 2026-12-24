# Sharing's markup, titles, footer, manifest, copy reuse, grants, and audience are
# cross-language contracts: the cases live in tests/shared/share.json. Do not restate a case
# here; add it to the fixture.

share_script <- function() {
  read_utf8(system.file("www", "commons-share", "commons-share.js", package = "commons"))
}

# `data-output-input` is read in script as `dataset.outputInput`.
dataset_name <- function(attribute) {
  name <- sub("^data-", "", attribute)
  gsub("-([a-z])", "\\U\\1", name, perl = TRUE)
}

test_that("wrapped outputs follow the shared fixture", {
  spec <- shared_fixture("share")$markup
  expect_gt(length(spec$wrap$cases), 0)

  for (case in spec$wrap$cases) {
    html <- share_wrap(case$html, case$kind, case$title)
    id <- regmatches(html, regexpr("(?<=data-commons-share=\")[^\"]+", html, perl = TRUE))
    expect_match(id, spec$id_pattern, label = case$name)
    expect_identical(html, gsub("{id}", id, case$expected, fixed = TRUE), label = case$name)
  }

  script <- share_script()
  expect_match(script, "[data-commons-share]", fixed = TRUE)
  for (attribute in spec$wrap$script_reads) {
    expect_match(script, paste0("dataset.", dataset_name(attribute)), fixed = TRUE)
  }
})

test_that("share controls carry what the script reads", {
  spec <- shared_fixture("share")$markup$controls
  expect_gt(length(spec$cases), 0)
  person <- list(guid = "u1", type = "user", name = "Ada", detail = "ada@example.com")
  rendered <- list(
    config = share_config_tag("output"),
    pick = share_results_ui(list(person), "add"),
    remove = share_people_ui(NULL, list(person), "remove"),
    update = share_status_ui(list(text = "Changed.", update = TRUE), "update"),
    copy = share_copy_button("https://connect.example.com/x/", "copy")
  )
  script <- share_script()

  for (case in spec$cases) {
    html <- as.character(rendered[[case$name]])
    tag <- regmatches(
      html,
      regexpr(sprintf("<[a-z]+[^>]*class=\"[^\"]*\\b%s\\b[^\"]*\"[^>]*>", case$class), html)
    )
    expect_length(tag, 1)
    expect_match(script, paste0(".", case$class), fixed = TRUE, label = case$name)
    for (attribute in case$attributes) {
      expect_match(tag, paste0(attribute, "=\""), fixed = TRUE, label = case$name)
      expect_match(script, paste0("dataset.", dataset_name(attribute)), fixed = TRUE, label = case$name)
    }
  }
})

test_that("shared titles follow the shared fixture", {
  spec <- shared_fixture("share")$titles
  expect_gt(length(spec$connect$cases), 0)

  for (case in spec$connect$cases) {
    if (!is.null(case$`repeat`)) {
      title <- share_title(strrep(case$`repeat`$text, case$`repeat`$times))
      expect_identical(nchar(title), as.integer(case$expected_chars), label = case$name)
    } else {
      expect_identical(share_title(case$input), case$expected, label = case$name)
    }
  }
  for (case in spec$fallback$cases) {
    expect_identical(share_fallback_title(case$app_title, case$noun), case$expected)
  }
  for (case in spec$clean$cases) {
    expect_identical(share_clean_title(case$input), case$expected, label = case$name)
  }
  for (case in spec$truncate$cases) {
    expect_identical(truncate_title(case$input, spec$truncate$max_chars), case$expected)
  }
})

test_that("the share footer follows the shared fixture", {
  spec <- shared_fixture("share")$footer
  expect_gt(length(spec$cases), 0)

  for (case in spec$cases) {
    expect_identical(
      share_footer_html(case$app, as.Date(case$date)),
      case$expected,
      label = case$name
    )
  }
})

test_that("the code fold follows the shared fixture", {
  spec <- shared_fixture("share")$code
  expect_gt(length(spec$cases), 0)

  for (case in spec$cases) {
    fold <- paste(share_code_html(case$kind, case$code, case$app_url), collapse = "")
    expected <- gsub("{language}", "r", case$expected, fixed = TRUE)
    expect_identical(fold, expected, label = case$name)
  }
})

test_that("a shared output's page follows the shared fixture", {
  spec <- shared_fixture("share")$output
  expect_gt(length(spec$cases), 0)
  dir <- withr::local_tempdir()

  for (case in spec$cases) {
    write_output_bundle(list(kind = "table", title = "Orders", html = case$markup), dir)
    page <- strsplit(read_utf8(file.path(dir, "index.html")), "</head>", fixed = TRUE)[[1]]
    for (text in case$head) {
      expect_match(paste0(page[1], "</head>"), text, fixed = TRUE, label = case$name)
    }
    for (text in case$body) {
      expect_match(page[2], text, fixed = TRUE, label = case$name)
    }
    for (text in case$body_excludes) {
      expect_no_match(page[2], text, fixed = TRUE, label = case$name)
    }
  }
})

test_that("a static bundle's manifest follows the shared fixture", {
  spec <- shared_fixture("share")$manifest
  expect_gt(length(spec$files), 0)
  dir <- withr::local_tempdir()
  for (path in names(spec$files)) {
    dir.create(dirname(file.path(dir, path)), recursive = TRUE, showWarnings = FALSE)
    writeBin(charToRaw(spec$files[[path]]), file.path(dir, path))
  }

  write_static_manifest(dir)

  manifest <- jsonlite::read_json(file.path(dir, "manifest.json"))
  expect_identical(manifest[c("version", "metadata")], spec$expected[c("version", "metadata")])
  expect_identical(manifest$files[order(names(manifest$files))], spec$expected$files[order(names(spec$expected$files))])
})

test_that("sharing again follows the shared fixture", {
  spec <- shared_fixture("share")$copies
  expect_gt(length(spec$cases), 0)

  for (case in spec$cases) {
    local({
      connect <- local_fake_connect()
      connect$content$earlier <- list(
        guid = "earlier",
        title = "Orders",
        access_type = "acl",
        owner_guid = case$copy_owner %||% "ada"
      )
      if (!is.null(case$copy_status)) {
        connect$fail[["GET content/earlier"]] <- as.integer(case$copy_status)
      }
      if (!is.null(case$role)) {
        connect$users$ada$user_role <- case$role
      }
      if (isTRUE(case$session_expired)) {
        connect$fail[["POST oauth/integrations/credentials"]] <- "session"
      }

      out <- tryCatch(
        list(value = sync_promise(
          connect_share_open("session-token", "publisher", "Orders", guid = "earlier")
        )),
        error = function(err) list(error = err)
      )

      if (case$expected == "refused") {
        expect_s3_class(out$error, "commons_share_error")
        expect_match(
          conditionMessage(out$error),
          share_error_messages[[case$reason]],
          fixed = TRUE,
          label = case$name
        )
      } else if (case$expected == "failed") {
        expect_s3_class(out$error, paste0("httr2_http_", case$copy_status))
      } else {
        reused <- case$expected == "reused"
        expect_identical(out$value$created, !reused, label = case$name)
        expect_identical(out$value$content$guid == "earlier", reused, label = case$name)
      }
      expect_false(is.null(connect$content$earlier), label = case$name)
      expect_identical(
        sum(connect$requests == "POST content"),
        as.integer(case$expected == "replaced"),
        label = case$name
      )
    })
  }
})

test_that("adding someone to a copy follows the shared fixture", {
  spec <- shared_fixture("share")$grant
  expect_gt(length(spec$cases), 0)

  for (case in spec$cases) {
    local({
      connect <- local_fake_connect()
      opened <- sync_promise(connect_share_open("session-token", "publisher", "Orders"))
      guid <- opened$content$guid
      sync_promise(connect_grant(opened$visitor, guid, case$principal$guid, case$principal$type))

      expect_length(connect$permissions[[guid]], 1)
      permission <- connect$permissions[[guid]][[1]]
      expect_identical(permission[names(case$expected)], case$expected, label = case$name)
    })
  }
})

test_that("the app's audience follows the shared fixture", {
  spec <- shared_fixture("share")$audience
  expect_gt(length(spec$cases), 0)
  directory <- spec$directory
  user <- function(guid) {
    name <- directory$users[[guid]]
    list(guid = guid, username = tolower(name), first_name = name, last_name = "", email = paste0(tolower(name), "@example.com"))
  }
  httr2::local_mocked_responses(function(req) {
    parts <- strsplit(sub("^/__api__/v1/", "", httr2::url_parse(req$url)$path), "/", fixed = TRUE)[[1]]
    if (parts[1] == "users" && !is.null(directory$users[[parts[2]]])) {
      return(json_response(req, user(parts[2])))
    }
    group <- if (parts[1] == "groups") directory$groups[[parts[2]]]
    if (!is.null(group) && length(parts) == 2) {
      return(json_response(req, list(guid = parts[2], name = group$name)))
    }
    if (!is.null(group) && identical(parts[3], "members")) {
      query <- httr2::url_parse(req$url)$query
      page <- as.integer(query$page_number %||% 1L)
      if (identical(page, group$failing_page)) {
        return(json_response(req, list(error = "boom"), 500L))
      }
      # Connect puts 10 members on a page unless asked for more.
      size <- min(as.integer(query$page_size %||% 10L), directory$member_page_limit)
      start <- (page - 1L) * size
      on_page <- seq_along(group$members) > start & seq_along(group$members) <= start + size
      return(json_response(req, list(
        results = lapply(group$members[on_page], user),
        total = length(group$members)
      )))
    }
    json_response(req, list(error = "not found"), 404L)
  })
  client <- list(server = "https://connect.example.com", api_key = "owner-key")

  for (case in spec$cases) {
    people <- sync_promise(connect_app_people(client, case$access))
    if (is.null(case$expected)) {
      expect_null(people, label = case$name)
    } else {
      guids <- vapply(people, `[[`, "", "guid")
      expect_setequal(guids, unlist(case$expected))
      expect_length(guids, length(case$expected))
    }
  }
})
