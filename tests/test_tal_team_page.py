def test_tal_team_page_serves_html(client):
    response = client.get("/northstarai-tal-team/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "צוות טל" in response.text


def test_tal_team_page_serves_photo(client):
    response = client.get("/northstarai-tal-team/photos/eliad.jpg")
    assert response.status_code == 200
