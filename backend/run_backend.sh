# flask environment variables
export FLASK_CONFIG="config/local-dev.py"
export FLASK_APP=vasp
export FLASK_ENV=development
export FLASK_DEBUG=True
export FLASK_RUN_PORT=4000
# Lets the wallet talk to counterparty VASPs on localhost over http. Never set this in a deployment.
export ALLOW_LOCAL_COUNTERPARTIES=true

pipenv run flask run
