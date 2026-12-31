library(commons)

# A document view on its own page, which the test sends the server's events to.
ui <- shiny::fluidPage(
  theme = commons_theme(),
  commons:::artifact_view_ui("chat", share_input = "share"),
  # The Share button shows only on a page with the sharing settings.
  shiny::div(class = "commons-share-config")
)

server <- function(input, output, session) {
  shiny::observeEvent(input$events, {
    for (event in jsonlite::fromJSON(input$events, simplifyVector = FALSE)) {
      session$sendCustomMessage("commons-artifact", c(list(view = "chat"), event))
    }
    session$sendCustomMessage("events-sent", TRUE)
  })
}

shiny::shinyApp(ui, server)
