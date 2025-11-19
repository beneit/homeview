from dash import html

"""
Capabilities
- Manage Models: All existing and properly initiated models should be displayed and can take on different states such as:
    - inactive: The model is not training, nor predicting new data
    - active: The model has been trained and is deployed. It is currently predicting new data (if it can)
    - manual retrain: after selecting the model we should be able to expand or reselect training data time frame, then retrain
  A model can be either inactive/active and it could be retrained (manually or automatically). Those two are independent
- Create Model:
    - Select the kind of model. For now, we will only implement an exponentially decaying Mean/Std Model. All available
      models will be available in a dictionary that's in the global namespace of this file
    - Select channels. All sensor channels can be selected/unselect (select all/unselect all) via some user-friendly method.
      The model is there for making future predictions for those sensor signals. Or technically, we create a model for the
      distribution of one signal vector that has been conditioned on past data.
    - Select data. Specify a cutoff date in the past. Anything else?
"""

models_dict = {}

def get_layout():
    return html.Div(
        [
            html.H2("📈 Models", style={"textAlign": "center"}),
            html.P("This section will host model training, evaluation, and live predictions."),
        ],
        style={"margin": "2em"},
    )