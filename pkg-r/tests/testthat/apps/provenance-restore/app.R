library(commons)

# Each question takes two rounds: a trusted calculation, then the answer.
rounds <- new.env()
rounds$tool <- TRUE
answer <- "There are 4 orders."

testthat::local_mocked_bindings(
  chat_perform = function(...) {
    rounds$current_tool <- rounds$tool
    rounds$tool <- !rounds$tool
    text <- if (rounds$current_tool) character() else answer
    coro::async_generator(function() {
      for (chunk in text) {
        yield(list(text = chunk))
      }
      coro::exhausted()
    })()
  },
  stream_merge_chunks = function(provider, result, chunk) chunk,
  stream_content_with_turns = function(
    provider,
    event,
    completion = NULL,
    turns = list()
  ) {
    list(ellmer::ContentText(event$text))
  },
  value_finish_reason = function(provider, result) "stop",
  value_turn_with_turns = function(
    provider,
    model,
    result,
    has_type = FALSE,
    turns = list()
  ) {
    contents <- if (rounds$current_tool) {
      list(ellmer::ContentToolRequest(
        id = "orders-call",
        name = "call_measure",
        arguments = list(name = "orders", arguments = "{}")
      ))
    } else {
      list(ellmer::ContentText(answer))
    }
    ellmer::AssistantTurn(contents, tokens = c(0, 0, 0), cost = 0)
  },
  .package = "ellmer",
  .env = globalenv()
)

provider <- ellmer::Provider(name = "provenance-restore-fake", base_url = "")
client <- ellmer::Chat[["new"]](
  provider = provider,
  model = ellmer::Model(name = "provenance-restore-fake")
)
sales <- data.frame(region = c("EMEA", "EMEA", "Americas", "APAC"))
agent <- agent(
  client,
  commons = commons(
    data_sources = list(sales = data_source(sales = sales)),
    semantic_layer = semantic_layer(
      measure("orders", "All orders.", function() sales, arguments = list())
    )
  )
)

ui <- shinychat::page_chat("Provenance", id = "chat", theme = commons_theme())

server <- function(input, output, session) {
  commons_server(
    "chat",
    agent,
    history = shinychat::history_options(
      restore_mode = "url",
      store = shinychat::FileConversationStore$new(
        Sys.getenv("COMMONS_TEST_HISTORY_DIR")
      ),
      title = NULL
    )
  )
}

shiny::shinyApp(ui, server)
