import pytest

from matching.posting_language import description_language

ENGLISH = (
    "We are looking for a security engineer to join our team. You will work with the platform team "
    "and you will have ownership of our cloud security controls. The role requires experience with "
    "AWS, Terraform and Kubernetes, and the skills to explain risk to the team. Your responsibilities "
    "include threat modelling, reviews and incident response for our customers."
)
GERMAN = (
    "Wir suchen eine erfahrene Security Engineer (m/w/d) für unser Team in Berlin. Sie sind "
    "verantwortlich für die Sicherheit unserer Cloud-Plattform und arbeiten eng mit dem "
    "Entwicklungsteam zusammen. Sie haben Erfahrung mit AWS und Kubernetes sowie gute Kenntnisse "
    "in Terraform. Wir bieten Ihnen eine flexible Arbeitszeit und die Möglichkeit, im Homeoffice "
    "zu arbeiten. Bitte senden Sie Ihre Bewerbung mit Lebenslauf an unser Team."
)
PORTUGUESE = (
    "Buscamos uma pessoa para atuar como Engenheira de Segurança em Nuvem. Você vai trabalhar com "
    "nossos times de produto e também com nossa equipe de infraestrutura. Requisitos: experiência "
    "com AWS e Kubernetes, conhecimento de Terraform e boas práticas de segurança. Não é necessário "
    "ter certificação. São oferecidos benefícios e a vaga é remota para pessoas de todo o Brasil, "
    "com foco no seu desenvolvimento e na sua carreira."
)
RUSSIAN = " ".join(["Наш клиент ищет руководителя команды безопасности приложений"] * 6)


@pytest.mark.parametrize(("text", "language"), [
    (ENGLISH, "english"),
    (GERMAN, "non_english"),
    (PORTUGUESE, "non_english"),
    (RUSSIAN, "non_english"),
    (f"<p>{GERMAN}</p>", "non_english"),
    ("Kurze Beschreibung auf Deutsch.", "unknown"),
    (None, "unknown"),
    # A German note in an English description does not make it German.
    (ENGLISH + " Deutschkenntnisse sind ein Plus.", "english"),
    # Half English is readable, so no note.
    (ENGLISH + " " + GERMAN, "english"),
])
def test_description_language(text, language):
    assert description_language(text) == language
