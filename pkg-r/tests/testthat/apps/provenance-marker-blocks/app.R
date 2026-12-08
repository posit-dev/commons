library(commons)

marker <- commons:::provenance_aside("A")
endings <- list(
  paragraph = "The answer is 42.",
  table = "| value |\n| ---: |\n| 2 |",
  list = "Results:\n\n- one\n- two",
  code = "```r\n1 + 1\n```"
)

ui <- bslib::page_fillable(
  theme = commons_theme(),
  !!!lapply(names(endings), shinychat::chat_ui)
)

server <- function(input, output, session) {
  for (id in names(endings)) {
    shinychat::chat_append(id, paste0(endings[[id]], marker))
  }
}
shiny::shinyApp(ui, server)
