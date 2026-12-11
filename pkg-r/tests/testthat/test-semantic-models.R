test_that("semantic model registries remain separate from definitions", {
  source <- test_semantic_source()
  state <- data_source_state(source)
  registry <- semantic_models_registry(list(sales_db = source))
  members <- registry_semantic_members(registry)

  expect_equal(members$name, c("region", "total_revenue"))
  expect_equal(members$kind, c("dimension", "metric"))
  expect_equal(members$source, rep("sales_db", 2))
  expect_equal(members$model, rep("ANALYTICS.PUBLIC.revenue_model", 2))
  expect_equal(members$parent, c("orders", NA_character_))
  expect_true(semantic_registry_has_metrics(registry))
  expect_length(state$dictionary$tables$sales$definitions, 0L)
})

test_that("semantic members resolve by model and logical-table aliases", {
  source <- test_semantic_source()
  state <- data_source_state(source)
  second <- test_semantic_model("finance_model", "total_revenue")
  state$semantic_models[[table_id_label(second$id)]] <- second
  members <- registry_semantic_members(
    semantic_models_registry(list(sales_db = source))
  )

  expect_error(
    resolve_semantic_member("total_revenue", members, "metric"),
    "ambiguous"
  )
  resolved <- resolve_semantic_member(
    "ANALYTICS.PUBLIC.revenue_model::total_revenue",
    members,
    "metric"
  )
  expect_equal(resolved$model, "ANALYTICS.PUBLIC.revenue_model")

  expect_error(
    resolve_semantic_member("orders.region", members, "dimension"),
    "ambiguous"
  )
  dimension <- resolve_semantic_member(
    "ANALYTICS.PUBLIC.revenue_model::orders.region",
    members,
    "dimension"
  )
  expect_equal(dimension$parent, "orders")
})

test_that("associated semantic models require their complete dependency closure", {
  orders <- DBI::Id(catalog = "main", schema = "sales", table = "orders")
  customers <- DBI::Id(
    catalog = "main",
    schema = "sales",
    table = "customers"
  )
  model <- new_semantic_model(
    DBI::Id(catalog = "main", schema = "sales", table = "sales_metrics"),
    "sales_metrics",
    backend = "databricks_metric_view",
    dependencies = list(orders, customers)
  )
  selected <- list(
    orders = list(id = orders),
    customers = list(id = customers)
  )

  expect_true(semantic_model_in_scope(model, selected))
  expect_false(semantic_model_in_scope(model, selected["orders"]))
  model$dependencies_complete <- FALSE
  expect_false(semantic_model_in_scope(model, selected))
})

test_that("semantic model context follows selected dependency tables", {
  orders <- DBI::Id(
    catalog = "ANALYTICS",
    schema = "PUBLIC",
    table = "ORDERS"
  )
  model <- new_semantic_model(
    DBI::Id(
      catalog = "ANALYTICS",
      schema = "PUBLIC",
      table = "REVENUE_MODEL"
    ),
    "revenue_model",
    backend = "snowflake_semantic_view",
    dependencies = list(orders),
    context = list(
      first_touch = "Use booked revenue.",
      retrieval = "Orders join customers by customer ID."
    )
  )
  source <- test_source()
  state <- data_source_state(source)
  state$relations <- list(orders = list(id = orders))
  state$semantic_models <- list(revenue = model)

  expect_equal(
    semantic_model_first_touch(source, "orders"),
    "Use booked revenue."
  )
  layer <- augment_context_layer(NULL, list(warehouse = source))
  expect_contains(context_layer_state(layer)$docs, "Orders join customers by customer ID.")
})

test_that("semantic first-touch context is delivered once across SQL tools", {
  source <- test_source()
  state <- data_source_state(source)
  id <- state$table_ids$sales
  state$relations <- list(sales = list(
    id = id,
    kind = "table",
    description = NULL,
    columns = data.frame(
      column = names(test_sales()),
      type = vapply(test_sales(), function(x) class(x)[[1]], character(1))
    )
  ))
  state$semantic_models <- list(revenue = new_semantic_model(
    DBI::Id(table = "revenue_model"),
    "revenue_model",
    backend = "snowflake_semantic_view",
    dependencies = list(id),
    context = list(first_touch = "Use booked revenue.")
  ))

  tracker <- new.env(parent = emptyenv())
  first <- describe_table_tool(source, "sales", tracker = tracker)
  second <- describe_table_tool(source, "sales", tracker = tracker)
  expect_match(first@value, "Use booked revenue.", fixed = TRUE)
  expect_no_match(second@value, "Use booked revenue.", fixed = TRUE)

  tracker <- new.env(parent = emptyenv())
  first <- run_sql_tool(
    source,
    "SELECT * FROM sales LIMIT 1",
    tracker = tracker
  )
  second <- run_sql_tool(
    source,
    "SELECT * FROM sales LIMIT 1",
    tracker = tracker
  )
  expect_match(first@value, "Use booked revenue.", fixed = TRUE)
  expect_no_match(second@value, "Use booked revenue.", fixed = TRUE)
})

test_that("native semantic members appear in pool search", {
  registry <- semantic_models_registry(list(sales_db = test_semantic_source()))
  out <- search_pool_text(
    list(),
    empty_definitions(),
    "revenue by region",
    semantic_models = registry
  )

  expect_match(out, "native metric", fixed = TRUE)
  expect_match(out, "total_revenue", fixed = TRUE)
  expect_match(out, "call_metrics dimension: region", fixed = TRUE)
})

test_that("unhydrated semantic models are searchable and describable", {
  source <- test_source()
  state <- data_source_state(source)
  model <- test_semantic_model()
  label <- table_id_label(model$id)
  state$semantic_stubs <- stats::setNames(list(
    new_semantic_model_stub(
      list(id = model$id, description = model$description),
      "snowflake_semantic_view"
    )
  ), label)
  reads <- 0L
  local_mocked_bindings(
    snowflake_read_semantic_model = function(...) {
      reads <<- reads + 1L
      model
    }
  )

  registry <- semantic_models_registry(list(sales_db = source))
  search <- search_pool_text(
    list(),
    empty_definitions(),
    "revenue semantics",
    semantic_models = registry
  )
  description <- source_describe(source, label)
  text <- semantic_model_description_text(description)

  expect_match(search, label, fixed = TRUE)
  expect_match(search, "Inspect with `describe_table`", fixed = TRUE)
  expect_match(text, paste0(label, "::total_revenue"), fixed = TRUE)
  expect_length(state$semantic_models, 0L)
  expect_equal(reads, 1L)
})

test_that("eager semantic models are describable without rereading metadata", {
  source <- test_semantic_source()
  state <- data_source_state(source)
  label <- names(state$semantic_models)[[1]]
  local_mocked_bindings(
    snowflake_read_semantic_model = function(...) {
      cli::cli_abort("Semantic model metadata was read again.")
    }
  )

  description <- source_describe(source, label)

  expect_s3_class(description, "commons_semantic_model_description")
  expect_match(
    semantic_model_description_text(description),
    paste0(label, "::total_revenue"),
    fixed = TRUE
  )
})

test_that("semantic model descriptions retain unreadable catalog entries", {
  source <- test_source()
  state <- data_source_state(source)
  model <- test_semantic_model()
  label <- table_id_label(model$id)
  state$semantic_stubs <- stats::setNames(list(
    new_semantic_model_stub(
      list(id = model$id, description = model$description),
      "snowflake_semantic_view"
    )
  ), label)
  local_mocked_bindings(
    snowflake_read_semantic_model = function(...) {
      cli::cli_abort("The current role cannot read this definition.")
    }
  )

  result <- describe_table_tool(source, label)

  expect_match(result@value, "is listed in the catalog", fixed = TRUE)
  expect_match(result@value, "current role cannot read", fixed = TRUE)
})

test_that("lazy semantic metrics hydrate from qualified names", {
  source <- test_source()
  state <- data_source_state(source)
  model <- test_semantic_model()
  label <- table_id_label(model$id)
  state$semantic_stubs <- stats::setNames(list(
    new_semantic_model_stub(
      list(id = model$id, description = model$description),
      "snowflake_semantic_view"
    )
  ), label)
  query <- NULL
  reads <- 0L
  local_mocked_bindings(
    snowflake_read_semantic_model = function(...) {
      reads <<- reads + 1L
      model
    },
    source_query_bind = function(source, sql, bindings) {
      query <<- sql
      data.frame(total_revenue = 42)
    }
  )
  agent_one_sources <- list(sales_db = source)
  agent_two_sources <- list(sales_db = source)

  result <- call_metrics_impl(
    empty_definitions(),
    agent_one_sources,
    new_handle_store(),
    metrics = paste0(label, "::total_revenue")
  )
  shared_source_result <- call_metrics_impl(
    empty_definitions(),
    agent_two_sources,
    new_handle_store(),
    metrics = paste0(label, "::total_revenue")
  )

  expect_match(query, "FROM SEMANTIC_VIEW", fixed = TRUE)
  expect_equal(result@extra$commons_tag, "A")
  expect_equal(result@extra$display$title, "Ran a trusted calculation")
  expect_equal(shared_source_result@extra$commons_tag, "A")
  expect_equal(reads, 1L)
})

test_that("semantic stubs earn fixed execution tools", {
  source <- test_source()
  state <- data_source_state(source)
  model <- test_semantic_model()
  label <- table_id_label(model$id)
  state$semantic_stubs <- stats::setNames(list(
    new_semantic_model_stub(
      list(id = model$id, description = model$description),
      "snowflake_semantic_view"
    )
  ), label)
  agent <- test_agent(data_sources = list(sales_db = source))
  tools <- vapply(agent$get_tools(), tool_name, character(1))

  expect_contains(tools, "search_pool")
  expect_contains(tools, "call_metrics")
  expect_contains(tools, "call_calculation")
})

test_that("pool search identifies native members' data sources", {
  registry <- semantic_models_registry(list(
    warehouse = test_semantic_source(),
    finance = test_semantic_source()
  ))
  out <- search_pool_text(
    list(),
    empty_definitions(),
    "total revenue",
    source_names = c("warehouse", "finance"),
    semantic_models = registry
  )

  expect_match(out, "sources: warehouse", fixed = TRUE)
  expect_match(out, "sources: finance", fixed = TRUE)
})

test_that("call_metrics dispatches native metrics through their model", {
  source <- test_semantic_source()
  sources <- list(sales_db = source)
  handles <- new_handle_store()
  query <- NULL
  local_mocked_bindings(
    source_query = function(source, sql) {
      query <<- sql
      data.frame(total_revenue = 1250)
    }
  )

  result <- call_metrics_impl(
    empty_definitions(),
    sources,
    handles,
    metrics = "total_revenue",
    dimensions = "region",
    where = list(list(column = "region", op = "=", value = "EMEA"))
  )

  expect_match(query, "FROM SEMANTIC_VIEW", fixed = TRUE)
  expect_match(query, "DIMENSIONS orders.region", fixed = TRUE)
  expect_match(query, "METRICS total_revenue", fixed = TRUE)
  expect_match(query, "WHERE (orders.region = 'EMEA')", fixed = TRUE)
  expect_equal(get_handle(handles, "r1")$total_revenue, 1250)
  expect_equal(result@extra$commons_tag, "A")
  expect_null(result@extra$display$label)
  expect_null(result@extra$display$value_preview)
  expect_match(
    result@extra$display$html,
    "Total realized revenue.",
    fixed = TRUE
  )
})

test_that("call_metrics does not mix native and data-dict metrics", {
  source <- definitions_source()
  state <- data_source_state(source)
  model <- test_semantic_model()
  state$semantic_models[[table_id_label(model$id)]] <- model
  sources <- list(sales_db = source)

  expect_error(
    call_metrics_impl(
      definitions_registry(sources),
      sources,
      new_handle_store(),
      metrics = c("big_revenue", "total_revenue")
    ),
    "either data-dict definitions or one native semantic model"
  )
})

test_that("call_metrics validates and binds native parameters", {
  source <- test_semantic_source()
  state <- data_source_state(source)
  model <- state$semantic_models[[1]]
  model$parameters <- list(threshold = new_typed_argument(
    "threshold",
    "number"
  ))
  state$semantic_models[[1]] <- model
  sources <- list(sales_db = source)
  semantic_registry <- semantic_models_registry(sources)
  query <- NULL
  bindings <- NULL
  local_mocked_bindings(
    source_query_bind = function(source, sql, values) {
      query <<- sql
      bindings <<- values
      data.frame(total_revenue = 42)
    }
  )

  result <- call_metrics_impl(
    empty_definitions(),
    sources,
    new_handle_store(),
    metrics = "total_revenue",
    arguments = '{"threshold":100}'
  )

  expect_match(query, "VARIABLES threshold => ?", fixed = TRUE)
  expect_equal(bindings, list(100))
  expect_equal(result@extra$commons_tag, "A")
  search <- search_pool_text(
    list(),
    empty_definitions(),
    "total revenue threshold",
    semantic_models = semantic_registry
  )
  expect_match(search, "`threshold` (number, required)", fixed = TRUE)
  expect_error(
    call_metrics_impl(
      empty_definitions(),
      sources,
      new_handle_store(),
      metrics = "total_revenue",
      arguments = '{"threshold":"high"}'
    ),
    "must be a number"
  )
})

test_that("native semantic metrics add pool and metric tools", {
  agent <- test_agent(
    data_sources = list(sales_db = test_semantic_source())
  )
  tools <- vapply(agent$get_tools(), tool_name, character(1))

  expect_contains(tools, "search_pool")
  expect_contains(tools, "call_metrics")
})

# The semantic model registry and resolution contract both packages consume.
# The Python suite runs the same cases from the same file. See
# tests/shared/README.md.
semantic_models_spec <- function() shared_fixture("semantic-models")

semantic_fixture_members <- function(spec) {
  source <- fixture_semantic_source(spec$models$values)
  registry_semantic_members(
    semantic_models_registry(list(warehouse = source)),
    "warehouse"
  )
}

test_that("the semantic registry lists the members the shared fixture says", {
  spec <- semantic_models_spec()
  members <- semantic_fixture_members(spec)
  expected <- spec$registry$members
  expect_gt(length(expected), 0)
  actual <- lapply(seq_len(nrow(members)), function(i) {
    row <- as.list(members[i, ])
    lapply(row, function(x) if (length(x) == 1L && is.na(x)) NULL else x)
  })
  expect_equal(actual, expected)
})

test_that("semantic names resolve as the shared fixture says", {
  spec <- semantic_models_spec()
  members <- semantic_fixture_members(spec)
  cases <- spec$resolution$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    names <- unlist(case$names)
    info <- paste(case$kind, paste(names, collapse = ","))
    result <- tryCatch(
      if (identical(case$kind, "filter")) {
        resolve_semantic_filters(names, members)
      } else {
        resolve_semantic_members(names, members, case$kind)
      },
      error = function(err) err
    )
    if (is.null(case$expected$error)) {
      keys <- vapply(seq_len(nrow(result)), function(i) {
        semantic_member_key(result[i, , drop = FALSE])
      }, character(1))
      expect_identical(as.list(keys), case$expected$keys, info = info)
    } else {
      expect_fixture_error(result, case$expected, info = info)
    }
  }
})

test_that("metric origins follow the shared fixture", {
  spec <- semantic_models_spec()
  members <- semantic_fixture_members(spec)
  definitions <- spec$models$definitions
  defs <- data.frame(
    name = vapply(definitions, `[[`, character(1), "name"),
    table = vapply(definitions, `[[`, character(1), "table"),
    kind = vapply(definitions, `[[`, character(1), "kind"),
    source = "warehouse"
  )
  cases <- spec$metric_origin$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    unread <- unlist(case$unread) %||%
      vapply(spec$models$stubs, `[[`, character(1), "label")
    result <- tryCatch(
      metric_origin(
        strip_token_braces(case$name),
        if (isTRUE(case$empty)) defs[0, , drop = FALSE] else defs,
        if (isTRUE(case$empty)) members[0, , drop = FALSE] else members,
        unread = unread,
        methods = isTRUE(case$methods)
      ),
      error = function(err) err
    )
    if (is.null(case$expected$error)) {
      expect_identical(result, case$expected$origin, info = case$name)
    } else {
      expect_fixture_error(result, case$expected, info = case$name)
    }
  }
})

test_that("search_pool renders native members and stubs as the shared fixture says", {
  spec <- semantic_models_spec()
  source <- fixture_semantic_source(spec$models$values, stubs = spec$models$stubs)
  registry <- semantic_models_registry(list(warehouse = source))
  defs <- list(defs = data.frame(
    name = character(), table = character(), kind = character(),
    label = character(), description = character(), details = character(),
    sql = character(), source = character(), mixed_grain = logical()
  ))
  cases <- spec$pool_text$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    expect_identical(
      search_pool_text(
        list(),
        defs,
        case$query,
        unlist(case$source_names) %||% character(),
        semantic_models = registry,
        calculations = calculations_registry(list(warehouse = source))
      ),
      case$text,
      info = case$query
    )
  }
  expect_identical(
    search_pool_text(
      list(),
      defs,
      "revenue",
      semantic_models = semantic_models_registry(list(warehouse = test_source()))
    ),
    spec$pool_text$empty
  )
})

test_that("search names the commons object's methods as the shared fixture says", {
  spec <- semantic_models_spec()
  source <- fixture_semantic_source(spec$models$values, stubs = spec$models$stubs)
  defs <- list(defs = data.frame(
    name = character(), table = character(), kind = character(),
    label = character(), description = character(), details = character(),
    sql = character(), source = character(), mixed_grain = logical()
  ))
  cases <- spec$pool_text$methods_cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    expect_identical(
      search_pool_text(
        list(),
        defs,
        case$query,
        unlist(case$source_names) %||% character(),
        semantic_models = semantic_models_registry(list(warehouse = source)),
        calculations = calculations_registry(list(warehouse = source)),
        methods = TRUE
      ),
      case$text,
      info = case$query
    )
  }
})

test_that("the commons overview matches the shared fixture", {
  spec <- semantic_models_spec()
  cases <- spec$overview$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    models <- if (isTRUE(case$models)) spec$models$values else list()
    after <- isTRUE(case$models_after)
    source <- fixture_semantic_source(
      if (after) list() else models,
      stubs = if (isTRUE(case$stubs)) spec$models$stubs else list()
    )
    built <- commons(
      data_sources = if (isTRUE(case$named)) list(warehouse = source) else source
    )
    # Run once before the models are added, so anything cached is stale after.
    for (query in case$then$search) built$search(query$query)
    if (after) {
      read <- data_source_state(fixture_semantic_source(models))
      state <- data_source_state(source)
      state$semantic_models <- c(state$semantic_models, read$semantic_models)
      state$calculations <- c(state$calculations, read$calculations)
    }
    for (query in case$then$search) {
      text <- built$search(query$query)
      for (mention in unlist(query$mentions)) {
        expect_true(grepl(mention, text, fixed = TRUE), info = mention)
      }
    }
    lines <- utils::capture.output(print(built))
    signature <- grepl("^  \\$\\w+\\(", lines)
    expect_identical(lines[!signature], unlist(case$lines), info = case$name)
    expect_identical(
      sub("^  \\$(\\w+)\\(.*", "\\1", lines[signature]),
      unlist(case$methods),
      info = case$name
    )
  }
})

test_that("context searches what the shared fixture's sources offer", {
  # Searching context builds a DuckDB full-text index, whose extension CRAN
  # cannot download.
  skip_on_cran()
  spec <- semantic_models_spec()
  cases <- Filter(function(case) length(case$then$context) > 0, spec$overview$cases)
  expect_gt(length(cases), 0)
  for (case in cases) {
    models <- if (isTRUE(case$models)) spec$models$values else list()
    after <- isTRUE(case$models_after)
    source <- fixture_semantic_source(
      if (after) list() else models,
      stubs = if (isTRUE(case$stubs)) spec$models$stubs else list()
    )
    built <- commons(
      data_sources = if (isTRUE(case$named)) list(warehouse = source) else source
    )
    for (query in case$then$context) built$context(query$query)
    if (after) {
      read <- data_source_state(fixture_semantic_source(models))
      state <- data_source_state(source)
      state$semantic_models <- c(state$semantic_models, read$semantic_models)
    }
    for (query in case$then$context) {
      text <- built$context(query$query)
      for (mention in unlist(query$mentions)) {
        expect_true(grepl(mention, text, fixed = TRUE), info = mention)
      }
    }
  }
})

test_that("an agent sees the models read before it is built, through the commons object's layer", {
  withr::local_options(commons.allow_unsafe_fallback = TRUE)
  spec <- semantic_models_spec()
  source <- fixture_semantic_source(list(), stubs = spec$models$stubs)
  built <- commons(data_sources = list(warehouse = source))
  first <- agent(test_client(), commons = built)
  expect_identical(
    object_private(first)$context_layer,
    commons_context_layer(commons_state_of(built))
  )

  read <- data_source_state(fixture_semantic_source(spec$models$values))
  state <- data_source_state(source)
  state$semantic_models <- c(state$semantic_models, read$semantic_models)
  state$calculations <- c(state$calculations, read$calculations)
  second <- agent(test_client(), commons = built)
  layer <- object_private(second)$context_layer

  expect_false(is.null(layer))
  expect_identical(layer, commons_context_layer(commons_state_of(built)))
  expect_identical(
    object_private(second)$semantic_models,
    semantic_models_registry(list(warehouse = source))
  )
  expect_gt(nrow(object_private(second)$semantic_models$members), 0)
  expect_gt(length(object_private(second)$calculations), 0)
})

test_that("refused native metric calls match the shared fixture", {
  spec <- semantic_models_spec()
  source <- fixture_semantic_source(spec$models$values)
  definitions <- spec$models$definitions
  defs <- data.frame(
    name = vapply(definitions, `[[`, character(1), "name"),
    table = vapply(definitions, `[[`, character(1), "table"),
    kind = vapply(definitions, `[[`, character(1), "kind"),
    source = "warehouse",
    label = NA_character_,
    description = NA_character_,
    details = NA_character_,
    sql = "1",
    mixed_grain = FALSE
  )
  cases <- spec$call_metrics$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    result <- tryCatch(
      query_metrics(
        list(defs = defs),
        list(warehouse = source),
        unlist(case$metrics),
        unlist(case$dimensions),
        arguments = case$arguments %||% "{}"
      ),
      error = function(err) err
    )
    expect_fixture_error(result, case$expected, info = case$name)
  }
})

test_that("semantic model descriptions match the shared fixture", {
  spec <- semantic_models_spec()
  models <- data_source_state(
    fixture_semantic_source(spec$models$values)
  )$semantic_models
  cases <- spec$description_text$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    model <- models[[case$model]]
    stub <- Filter(function(s) identical(s$label, case$model), spec$models$stubs)
    description <- structure(
      list(
        name = case$model,
        kind = "snowflake_semantic_view",
        description = if (is.null(model)) stub[[1]]$description else model$description,
        model = model,
        error = if (!is.null(case$error)) simpleError(case$error)
      ),
      class = "commons_semantic_model_description"
    )
    expect_identical(
      semantic_model_description_text(description),
      case$text,
      info = case$model
    )
  }
})

test_that("semantic first-touch context follows the shared fixture", {
  section <- semantic_models_spec()$first_touch
  source <- test_source()
  state <- data_source_state(source)
  state$manifest <- NULL
  state$relations <- lapply(section$relations, function(relation) {
    list(
      id = do.call(DBI::Id, relation$id),
      identity = if (!is.null(relation$identity)) do.call(DBI::Id, relation$identity)
    )
  })
  models <- lapply(section$models, function(model) {
    new_semantic_model(
      DBI::Id(catalog = "ANALYTICS", schema = "PUBLIC", table = model$label),
      model$label,
      backend = "snowflake_semantic_view",
      dependencies = lapply(model$dependencies, function(id) do.call(DBI::Id, id)),
      context = list(first_touch = unlist(model$context))
    )
  })
  state$semantic_models <- stats::setNames(
    models,
    vapply(section$models, `[[`, character(1), "label")
  )
  expect_gt(length(section$cases), 0)
  for (case in section$cases) {
    expect_identical(
      as.list(semantic_model_first_touch(source, case$table)),
      case$expected,
      info = case$table
    )
  }
})

test_that("verified queries resolve as the shared fixture says", {
  spec <- semantic_models_spec()
  source <- fixture_semantic_source(spec$models$values)
  calculations <- calculations_registry(list(warehouse = source))
  expect_identical(
    as.list(vapply(calculations, `[[`, character(1), "key")),
    spec$calculations$keys
  )
  cases <- spec$calculations$cases
  expect_gt(length(cases), 0)
  for (case in cases) {
    result <- tryCatch(
      resolve_calculation(calculations, case$name, source_name = case$source),
      error = function(err) err
    )
    if (is.null(case$expected$error)) {
      expect_identical(result$key, case$expected$key, info = case$name)
    } else {
      expect_fixture_error(result, case$expected, info = case$name)
    }
  }
})
