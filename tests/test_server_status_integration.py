def test_server_status_route_is_registered_and_reachable_from_rail(flask_app):
    assert 'server_status.server_status' in flask_app.view_functions
    source = flask_app.jinja_loader.get_source(flask_app.jinja_env, 'base_server.html')[0]
    assert "'server_status.server_status'" in source
