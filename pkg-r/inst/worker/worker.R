# This file is loaded only inside the isolated callr worker. Its functions may
# mutate that process's global environment and temporarily replace bindings.

worker_guardrails <- function(work_dir, network = "none") {
  normalize <- base::normalizePath
  file_exists <- base::file.exists
  dir_exists <- base::dir.exists
  path_exists <- function(path) {
    file_exists(path) || dir_exists(path)
  }
  canonical_path <- function(path) {
    path <- path.expand(path)
    if (!grepl("^([A-Za-z]:[/\\\\]|[/\\\\]{1,2})", path)) {
      path <- file.path(getwd(), path)
    }
    suffix <- character()
    # Resolving an existing ancestor exposes symlinks beneath nonexistent paths.
    while (!path_exists(path) && !identical(dirname(path), path)) {
      suffix <- c(basename(path), suffix)
      path <- dirname(path)
    }
    path <- normalize(path, winslash = "/", mustWork = FALSE)
    if (length(suffix)) {
      path <- do.call(file.path, as.list(c(path, suffix)))
    }
    if (nchar(path) > 1L && !grepl("^[A-Za-z]:/$", path)) {
      path <- sub("/+$", "", path)
    }
    path
  }
  canonical_paths <- function(paths) {
    unique(vapply(paths, canonical_path, character(1), USE.NAMES = FALSE))
  }
  package_dirs <- unlist(
    lapply(.libPaths(), base::list.dirs, recursive = FALSE, full.names = TRUE),
    use.names = FALSE
  )
  read_roots <- canonical_paths(c(R.home(), .libPaths(), package_dirs, work_dir))
  write_roots <- canonical_paths(work_dir)
  windows <- identical(Sys.info()[["sysname"]], "Windows")

  in_roots <- function(path, roots) {
    if (windows) {
      path <- tolower(path)
      roots <- tolower(roots)
    }
    any(vapply(
      roots,
      function(root) {
        identical(path, root) ||
          identical(root, "/") ||
          startsWith(path, paste0(root, "/"))
      },
      logical(1)
    ))
  }
  deny <- function(kind, target = NULL) {
    detail <- if (is.null(target)) "" else paste0(" to '", target, "'")
    stop("commons run_r guardrails denied ", kind, detail, call. = FALSE)
  }
  check_path <- function(paths, access) {
    if (is.null(paths)) {
      return(invisible())
    }
    if (inherits(paths, "connection")) {
      description <- tryCatch(
        summary(paths)$description,
        error = function(e) ""
      )
      if (
        !nzchar(description) ||
          description %in% c("stdin", "stdout", "stderr", "terminal") ||
          startsWith(description, "textConnection") ||
          startsWith(description, "rawConnection")
      ) {
        return(invisible())
      }
      paths <- description
    }
    paths <- as.character(paths)
    paths <- paths[!is.na(paths) & nzchar(paths)]
    for (path in paths) {
      uri <- grepl("^[A-Za-z][A-Za-z0-9+.-]*:", path) &&
        !grepl("^[A-Za-z]:[/\\\\]", path)
      if (uri) {
        if (startsWith(tolower(path), "file:")) {
          deny(paste(access, "access"), path)
        }
        if (identical(network, "none")) {
          deny("network access", path)
        }
        next
      }
      resolved <- canonical_path(path)
      roots <- if (identical(access, "write")) write_roots else read_roots
      if (!in_roots(resolved, roots)) {
        deny(paste(access, "access"), path)
      }
    }
    invisible()
  }
  namespace_function <- function(package, name) {
    get(name, envir = asNamespace(package), inherits = FALSE)
  }
  matched_arguments <- function(original, args) {
    call <- as.call(c(list(quote(.guarded_call)), args))
    names(call) <- c("", names(args))
    match.call(original, call, expand.dots = FALSE)
  }
  path_hook <- function(
    package,
    name,
    access,
    argument,
    dots = FALSE,
    exclude = character()
  ) {
    original <- namespace_function(package, name)
    replacement <- function(...) {
      args <- list(...)
      if (identical(name, "load") && is.null(args$envir)) {
        args$envir <- parent.frame()
      }
      matched <- matched_arguments(original, args)
      paths <- if (dots) {
        values <- as.list(matched$...)
        value_names <- names(values)
        if (is.null(value_names)) {
          value_names <- rep("", length(values))
        }
        values <- values[!nzchar(value_names) | !value_names %in% exclude]
        unlist(values, use.names = FALSE)
      } else if (!is.null(matched[[argument]])) {
        matched[[argument]]
      } else {
        NULL
      }
      check_path(paths, access)
      do.call(original, args)
    }
    list(package = package, name = name, replacement = replacement)
  }
  named_path_hook <- function(package, name, access, argument, default = NULL) {
    original <- namespace_function(package, name)
    replacement <- function(...) {
      args <- list(...)
      path <- args[[argument]]
      if (is.null(path)) {
        path <- default
      }
      check_path(path, access)
      do.call(original, args)
    }
    list(package = package, name = name, replacement = replacement)
  }
  pair_hook <- function(package, name, first_access, second_access) {
    original <- namespace_function(package, name)
    replacement <- function(...) {
      args <- list(...)
      matched <- matched_arguments(original, args)
      formal_names <- names(formals(original))
      check_path(matched[[formal_names[[1L]]]], first_access)
      check_path(matched[[formal_names[[2L]]]], second_access)
      do.call(original, args)
    }
    list(package = package, name = name, replacement = replacement)
  }
  arguments_hook <- function(package, name, accesses) {
    original <- namespace_function(package, name)
    replacement <- function(...) {
      args <- list(...)
      matched <- matched_arguments(original, args)
      for (argument in names(accesses)) {
        check_path(matched[[argument]], accesses[[argument]])
      }
      do.call(original, args)
    }
    list(package = package, name = name, replacement = replacement)
  }
  connection_hook <- function(name) {
    original <- namespace_function("base", name)
    replacement <- function(...) {
      args <- list(...)
      matched <- matched_arguments(original, args)
      description <- matched$description
      open <- matched$open
      if (is.null(description)) description <- ""
      if (is.null(open)) open <- ""
      access <- if (grepl("[wa+]", open)) "write" else "read"
      check_path(description, access)
      do.call(original, args)
    }
    list(package = "base", name = name, replacement = replacement)
  }
  open_connection_hook <- function() {
    original <- namespace_function("base", "open.connection")
    replacement <- function(con, open = "r", blocking = TRUE, ...) {
      access <- if (grepl("[wa+]", open)) "write" else "read"
      check_path(con, access)
      original(con, open = open, blocking = blocking, ...)
    }
    list(
      package = "base",
      name = "open.connection",
      replacement = replacement
    )
  }
  save_hook <- function() {
    original <- namespace_function("base", "save")
    replacement <- function(
      ...,
      list = character(),
      file = stop("'file' must be specified"),
      ascii = FALSE,
      version = NULL,
      envir = parent.frame(),
      compress = isTRUE(!ascii),
      compression_level,
      eval.promises = TRUE,
      precheck = TRUE
    ) {
      check_path(file, "write")
      dots <- as.list(substitute(list(...)))[-1L]
      dot_names <- vapply(dots, deparse1, character(1))
      args <- list(
        list = unique(c(dot_names, list)),
        file = file,
        ascii = ascii,
        version = version,
        envir = envir,
        compress = compress,
        eval.promises = eval.promises,
        precheck = precheck
      )
      if (!missing(compression_level)) {
        args$compression_level <- compression_level
      }
      do.call(original, args)
    }
    list(package = "base", name = "save", replacement = replacement)
  }
  denied_hook <- function(package, name, kind) {
    original <- namespace_function(package, name)
    replacement <- function(...) {
      deny(kind)
      do.call(original, list(...))
    }
    list(package = package, name = name, replacement = replacement)
  }

  read_arguments <- c(
    file.access = "names", list.files = "path", list.dirs = "path",
    dir = "path", normalizePath = "path", setwd = "dir",
    readLines = "con", readChar = "con", readBin = "con", scan = "file",
    dget = "file", load = "file", readRDS = "file", source = "file",
    sys.source = "file", parse = "file",
    read.dcf = "file", readRenviron = "path", dyn.load = "x"
  )
  write_arguments <- c(
    dir.create = "path", unlink = "x", Sys.chmod = "paths",
    Sys.setFileTime = "path", sink = "file"
  )
  pair_access <- list(
    file.rename = c("write", "write"),
    file.copy = c("read", "write"),
    file.append = c("write", "read"),
    file.symlink = c("read", "write"),
    file.link = c("read", "write")
  )
  hooks <- c(
    list(
      path_hook("base", "file.exists", "read", "...", dots = TRUE),
      path_hook("base", "dir.exists", "read", "paths"),
      path_hook(
        "base", "file.info", "read", "...", dots = TRUE,
        exclude = "extra_cols"
      ),
      path_hook("base", "Sys.readlink", "read", "paths"),
      path_hook("base", "Sys.glob", "read", "paths"),
      path_hook("base", "file.show", "read", "...", dots = TRUE)
    ),
    Map(
      function(name, argument) path_hook("base", name, "read", argument),
      names(read_arguments),
      unname(read_arguments)
    ),
    list(
      path_hook(
        "base", "file.create", "write", "...", dots = TRUE,
        exclude = "showWarnings"
      ),
      path_hook("base", "file.remove", "write", "...", dots = TRUE)
    ),
    Map(
      function(name, argument) path_hook("base", name, "write", argument),
      names(write_arguments),
      unname(write_arguments)
    ),
    list(
      path_hook("base", "writeLines", "write", "con"),
      path_hook("base", "writeChar", "write", "con"),
      path_hook("base", "writeBin", "write", "con"),
      path_hook("base", "dput", "write", "file"),
      path_hook("base", "saveRDS", "write", "file"),
      path_hook("base", "write.dcf", "write", "file"),
      named_path_hook("base", "cat", "write", "file", ""),
      save_hook()
    ),
    Map(
      function(name, access) {
        pair_hook("base", name, access[[1L]], access[[2L]])
      },
      names(pair_access),
      unname(pair_access)
    ),
    lapply(c("file", "gzfile", "bzfile", "xzfile", "fifo"), connection_hook),
    list(
      path_hook("base", "unz", "read", "description"),
      open_connection_hook()
    ),
    lapply(
      c("system", "system2", "pipe"),
      function(name) denied_hook("base", name, "subprocess creation")
    ),
    list(denied_hook("utils", "browseURL", "subprocess creation"))
  )
  if (exists("shell", envir = baseenv(), inherits = FALSE)) {
    hooks <- c(hooks, list(denied_hook("base", "shell", "subprocess creation")))
  }
  for (package in c("base", "utils")) {
    namespace <- asNamespace(package)
    if (exists("shell.exec", envir = namespace, inherits = FALSE)) {
      hooks <- c(
        hooks,
        list(denied_hook(package, "shell.exec", "subprocess creation"))
      )
    }
  }
  if (identical(network, "none")) {
    hooks <- c(
      hooks,
      lapply(
        c("url", "socketConnection", "serverSocket", "socketAccept"),
        function(name) denied_hook("base", name, "network access")
      ),
      lapply(
        c("download.file", "url.show"),
        function(name) denied_hook("utils", name, "network access")
      )
    )
  } else {
    hooks <- c(
      hooks,
      list(
        connection_hook("url"),
        pair_hook("utils", "download.file", "read", "write"),
        arguments_hook(
          "utils",
          "url.show",
          c(url = "read", file = "write")
        )
      )
    )
  }
  attach(NULL, name = "commons:guardrails")
  assign(
    ".commons_guardrails",
    hooks,
    envir = as.environment("commons:guardrails")
  )
  invisible(TRUE)
}

worker_init <- function(
  callr_dir,
  work_dir,
  dll_path,
  network = "none",
  protection = "sandbox",
  sandbox_mode = "auto"
) {
  setwd(work_dir)
  options(width = 80, cli.num_colors = 1)
  worker_lib <- file.path(work_dir, "library")
  dir.create(worker_lib)
  .libPaths(c(worker_lib, .libPaths()))
  if (!protection %in% c("sandbox", "guardrails")) {
    stop("unknown run_r protection mode: ", protection)
  }
  if (identical(protection, "guardrails")) {
    # Initialize trusted worker dependencies before guardrails replace base
    # bindings; package startup may legitimately inspect system resources.
    loadNamespace("evaluate")
    loadNamespace("ragg")
    requireNamespace("bit64", quietly = TRUE)
    return(invisible(TRUE))
  }
  sysname <- Sys.info()[["sysname"]]
  if (!sysname %in% c("Linux", "Darwin")) {
    stop(
      "commons cannot sandbox the run_r session on ",
      sysname,
      "; only Linux and macOS are supported."
    )
  }
  if (is.na(dll_path)) {
    stop(
      "commons cannot sandbox the run_r session: its compiled library was ",
      "not found. Install commons as a package, or bundle its src/ directory ",
      "so load_all() can compile it."
    )
  }
  if (!("commons" %in% names(getLoadedDLLs()))) {
    dyn.load(dll_path)
  }
  resolve <- function(paths) {
    vapply(
      paths,
      function(p) tryCatch(normalizePath(p), error = function(e) p),
      character(1),
      USE.NAMES = FALSE
    )
  }
  # The sandboxes match symlink-free paths: Connect's packrat library is a
  # farm of symlinks into a shared cache, and macOS's /tmp and /var live
  # under /private, so grant resolved paths alongside the originals. Only
  # symlinked packages get their own rule: Seatbelt fails to compile a profile
  # with a rule per package on a library of thousands.
  pkg_dirs <- list.dirs(.libPaths(), recursive = FALSE)
  pkg_targets <- resolve(pkg_dirs)
  pkg_targets <- pkg_targets[pkg_targets != pkg_dirs]
  os_roots <- switch(
    sysname,
    Linux = c(
      "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt/R"
    ),
    Darwin = c(
      "/usr", "/bin", "/sbin", "/System", "/Library",
      "/private/etc", "/private/var/db", "/opt", "/dev"
    )
  )
  read_roots <- unique(c(
    R.home(),
    .libPaths(),
    pkg_targets,
    os_roots
  ))
  read_roots <- read_roots[dir.exists(read_roots)]
  read_roots <- unique(c(read_roots, resolve(read_roots)))
  # callr writes each call's result file into callr_dir, so the worker must be
  # able to write there for results to make it back.
  write_roots <- c(callr_dir, work_dir)
  write_roots <- unique(c(write_roots, resolve(write_roots)))
  # callr reports status on fd 3 and saves stdout/stderr while a call runs.
  callr_data <- as.environment("tools:callr")[["__callr_data__"]]
  preserve_fds <- c(
    3L,
    callr_data[[".__stdout__"]],
    callr_data[[".__stderr__"]]
  )
  .Call(
    getNativeSymbolInfo("c_sandbox_engage", PACKAGE = "commons"),
    read_roots,
    write_roots,
    # 8 GiB leaves ample headroom for light R; a lower Connect limit still applies.
    8 * 1024^3,
    sandbox_mode,
    preserve_fds,
    network
  )
  # Register methods for integer64 columns transferred from ODBC results.
  requireNamespace("bit64", quietly = TRUE)
  invisible(TRUE)
}

# Define measure/helper sources in the worker's global env so the model can
# read them. Parsing with keep.source here (the worker is non-interactive, so
# it defaults off) keeps comments when a function is printed.
worker_define_functions <- function(fn_sources) {
  for (nm in names(fn_sources)) {
    fn <- eval(
      parse(text = fn_sources[[nm]], keep.source = TRUE),
      envir = globalenv()
    )
    assign(nm, fn, envir = globalenv())
  }
  invisible(TRUE)
}

worker_run_code <- function(
  code,
  new_handles,
  plot_width,
  plot_height,
  plot_pixel_ratio,
  evaluate,
  new_output_handler
) {
  for (id in names(new_handles)) {
    assign(id, new_handles[[id]], envir = globalenv())
  }

  segments <- list()
  add <- function(type, ...) {
    segments[[length(segments) + 1L]] <<- list(type = type, ...)
  }

  # evaluate emits a recordedplot per plot-modifying step; only flush the
  # prior state when the new one doesn't build on it (btw's run_r prior art).
  is_prefix <- function(x, y) {
    x <- x[[1]]
    y <- y[[1]]
    length(x) <= length(y) && identical(x[], y[seq_along(x)])
  }

  last_plot <- NULL
  flush_plot <- function() {
    if (is.null(last_plot)) {
      return()
    }
    add(
      "plot",
      png = render_plot(plot_pixel_ratio),
      model_png = render_plot(1L)
    )
    last_plot <<- NULL
  }
  # Return the image's bytes rather than its path: the host reads no file the
  # worker names, since a path could point anywhere outside the sandbox.
  render_plot <- function(pixel_ratio) {
    path <- tempfile("plot-", fileext = ".png")
    on.exit(unlink(path), add = TRUE)
    # HTML displays this 2x image at half its pixel dimensions, giving browsers
    # two image pixels per CSS pixel. Scaling resolution too preserves text and
    # point sizes at the logical display size.
    ragg::agg_png(
      path,
      width = plot_width * pixel_ratio,
      height = plot_height * pixel_ratio,
      res = 72 * pixel_ratio,
      scaling = 1.5
    )
    tryCatch(
      grDevices::replayPlot(last_plot),
      finally = grDevices::dev.off()
    )
    readBin(path, "raw", file.size(path))
  }

  handler <- new_output_handler(
    source = function(src, expr) {
      add("source", text = sub("\n$", "", src$src))
    },
    text = function(text) {
      flush_plot()
      add("text", text = text)
      text
    },
    graphics = function(plot) {
      if (!is.null(last_plot) && !is_prefix(last_plot, plot)) {
        flush_plot()
      }
      last_plot <<- plot
      plot
    },
    message = function(msg) {
      flush_plot()
      add("message", text = sub("\n$", "", conditionMessage(msg)))
      msg
    },
    warning = function(warn) {
      flush_plot()
      add("warning", text = conditionMessage(warn))
      warn
    },
    error = function(err) {
      flush_plot()
      add("error", text = conditionMessage(err))
      err
    },
    value = function(value, visible) {
      if (visible) {
        flush_plot()
        lines <- utils::capture.output(print(value))
        if (length(lines) > 100) {
          lines <- c(
            lines[1:100],
            sprintf("... (%d more lines not shown)", length(lines) - 100)
          )
        }
        # Printing invisibly (e.g. a ggplot, which draws to the device and
        # returns nothing) yields no lines; skip the otherwise-empty segment.
        if (length(lines)) {
          add("text", text = paste(lines, collapse = "\n"))
        }
      }
    }
  )

  restore <- worker_engage_guardrails()
  on.exit(restore(), add = TRUE)

  evaluate(
    code,
    envir = globalenv(),
    stop_on_error = 1,
    new_device = TRUE,
    output_handler = handler
  )
  flush_plot()

  list(segments = segments)
}

# Swaps in the guardrail hooks, when the worker has them, and returns the
# function that restores the originals.
worker_engage_guardrails <- function() {
  guardrails <- if ("commons:guardrails" %in% search()) {
    get(
      ".commons_guardrails",
      envir = as.environment("commons:guardrails"),
      inherits = FALSE
    )
  }
  restore <- list()
  for (hook in guardrails) {
    namespace <- asNamespace(hook$package)
    environments <- list(namespace)
    attached_name <- paste0("package:", hook$package)
    # Attached exports are copied bindings rather than namespace lookups.
    if (attached_name %in% search()) {
      attached <- as.environment(attached_name)
      if (!identical(attached, namespace) &&
        exists(hook$name, envir = attached, inherits = FALSE)) {
        environments <- c(environments, list(attached))
      }
    }
    for (environment in environments) {
      original <- get(hook$name, envir = environment, inherits = FALSE)
      locked <- bindingIsLocked(hook$name, environment)
      if (locked) {
        unlockBinding(hook$name, environment)
      }
      assign(hook$name, hook$replacement, envir = environment)
      if (locked) {
        lockBinding(hook$name, environment)
      }
      restore[[length(restore) + 1L]] <- list(
        name = hook$name,
        environment = environment,
        original = original,
        locked = locked
      )
    }
  }
  function() {
    for (item in rev(restore)) {
      if (bindingIsLocked(item$name, item$environment)) {
        unlockBinding(item$name, item$environment)
      }
      assign(item$name, item$original, envir = item$environment)
      if (item$locked) {
        lockBinding(item$name, item$environment)
      }
    }
  }
}

# Documents knit a piece at a time in the document's own directory. Code is
# folded and data frames print as tables; errors are kept in the output and
# recorded.
worker_knit_init <- function(dir) {
  setwd(dir)
  state <- attach(NULL, name = "commons:knit")
  state$commons <- worker_commons_proxy(file.path(dir, ".commons"))
  state$errors <- character()
  state$figs <- file.path(dir, "figs")
  escape <- function(x) {
    x <- gsub("&", "&amp;", x, fixed = TRUE)
    x <- gsub("<", "&lt;", x, fixed = TRUE)
    gsub(">", "&gt;", x, fixed = TRUE)
  }
  knitr::render_markdown()
  knitr::opts_knit$set(progress = FALSE, verbose = FALSE)
  knitr::opts_chunk$set(
    fig.path = file.path(state$figs, "fig-"),
    dev = "ragg_png",
    dpi = 144,
    fig.width = 7,
    fig.height = 4.2,
    fig.show = "hold",
    results = "hold",
    error = TRUE,
    warning = FALSE,
    message = FALSE,
    comment = "#>"
  )
  # The HTML these hooks write ends with a blank line: otherwise Markdown that
  # follows directly, such as a plot, is read as part of the HTML block.
  knitr::knit_hooks$set(
    source = function(x, options) {
      # `merge_code_folds()` matches this markup to merge adjacent folds.
      paste0(
        "\n<details class=\"commons-code\"><summary>Code</summary>\n\n```r\n",
        paste(x, collapse = "\n"),
        "\n```\n\n</details>\n\n"
      )
    },
    error = function(x, options) {
      message <- gsub("(^|\n)#> ?(! )?", "\\1", trimws(x))
      message <- sub("^Error[^:\n]*:\\s*", "", message)
      state$errors <- c(state$errors, trimws(message))
      paste0("\n<div class=\"commons-cell-error\">", escape(x), "</div>\n\n")
    }
  )
  registerS3method(
    "knit_print",
    "data.frame",
    function(x, ...) {
      knitr::asis_output(worker_table_markdown(x))
    },
    envir = asNamespace("knitr")
  )
  invisible(TRUE)
}

# A data frame's first rows as a Markdown table. A backslash before each ASCII
# punctuation mark makes it literal, so a cell shows its text as written,
# neither markup nor Markdown. kable writes `|` as an entity itself.
worker_table_markdown <- function(x) {
  literal <- function(text) {
    text <- gsub("\r\n|[\r\n]", " ", text)
    gsub("([!-/:-@[-`{}~])", "\\\\\\1", text, perl = TRUE)
  }
  x <- as.data.frame(x)
  named_rows <- .row_names_info(x) > 0L
  x <- utils::head(x, 50)
  nested <- vapply(x, is.list, logical(1))
  x[nested] <- lapply(x[nested], function(col) {
    vapply(col, function(value) paste(as.character(value), collapse = ", "), character(1))
  })
  text <- vapply(x, function(col) is.character(col) || is.factor(col), logical(1))
  x[text] <- lapply(x[text], function(col) literal(as.character(col)))
  names(x) <- literal(names(x))
  # Row names go in a column of their own: once folded, two can match,
  # and a data frame refuses duplicate row names.
  if (named_rows) {
    x <- cbind(stats::setNames(data.frame(literal(rownames(x))), " "), x)
  }
  paste(c("", knitr::kable(x, row.names = FALSE), "", ""), collapse = "\n")
}

# A stand-in for the host's commons. Each method asks the host to run the
# call on the real object, which holds the connections this session must not,
# and waits for the answer to appear in `dir`.
worker_commons_proxy <- function(dir) {
  count <- 0L
  request <- function(method, args) {
    count <<- count + 1L
    id <- paste0(Sys.getpid(), "-", count)
    path <- file.path(dir, paste0(id, ".rds"))
    signalCondition(structure(
      list(message = "commons request", id = id, method = method, args = args),
      class = c("commons_request", "callr_message", "condition")
    ))
    while (!file.exists(path)) {
      Sys.sleep(0.01)
    }
    response <- readRDS(path)
    unlink(path)
    if (!is.null(response$error)) {
      stop(response$error, call. = FALSE)
    }
    response$value
  }
  structure(
    list(
      measure = function(name, arguments = list()) {
        request("measure", list(name = name, arguments = arguments))
      },
      metrics = function(
        metrics,
        dimensions = NULL,
        filters = NULL,
        where = NULL,
        arguments = list(),
        source = NULL
      ) {
        request("metrics", list(
          metrics = metrics,
          dimensions = dimensions,
          filters = filters,
          where = where,
          arguments = arguments,
          source = source
        ))
      },
      calculation = function(name, arguments = list(), source = NULL) {
        request("calculation", list(
          name = name,
          arguments = arguments,
          source = source
        ))
      },
      run_sql = function(query, source = NULL) {
        request("run_sql", list(query = query, source = source))
      }
    ),
    class = "commons_proxy"
  )
}

worker_knit_unit <- function(kind, text) {
  state <- as.environment("commons:knit")
  state$errors <- character()
  unlink(list.files(state$figs, full.names = TRUE))
  restore <- worker_engage_guardrails()
  on.exit(restore(), add = TRUE)

  source <- if (kind == "inline") paste0("`r ", text, "`") else text
  output <- tryCatch(
    {
      output <- knitr::knit(text = source, quiet = TRUE, envir = globalenv())
      worker_embed_figures(output, list.files(state$figs, full.names = TRUE))
    },
    error = function(err) {
      knitr::knit_hooks$get("error")(conditionMessage(err), list())
    }
  )
  list(
    output = output,
    errors = state$errors
  )
}

# Read figures inside the sandbox: a model-written path may be a symlink to
# a file the worker can't read. Other paths stay links the view can't load.
worker_embed_figures <- function(markdown, figures) {
  for (path in figures) {
    uri <- paste0(
      "data:image/png;base64,",
      gsub("\n", "", jsonlite::base64_enc(readBin(path, "raw", file.size(path))))
    )
    markdown <- gsub(path, uri, markdown, fixed = TRUE)
  }
  markdown
}
