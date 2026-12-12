# import_data/forms.py

from django import forms


class CSVUploadForm(forms.Form):
    """
    Base form for handling CSV file uploads.
    """
    csv_file = forms.FileField()

    def clean_csv_file(self):
        """
        Validate that the uploaded file is a valid CSV.
        """
        file = self.cleaned_data.get('csv_file')

        if not file.name.endswith('.csv'):
            raise forms.ValidationError("File is not a valid CSV.")
        
        # Optionally, you can check the file's content type (MIME type) for additional validation
        if file.content_type != 'text/csv':
            raise forms.ValidationError("Uploaded file is not of type CSV.")

        return file


class ImportForm(CSVUploadForm):
    """
    Generic CSV upload form for legacy & bulk imports.
    Inherits from CSVUploadForm for CSV file handling.
    """
    pass


class PolicyAmendmentUploadForm(forms.Form):
    """
    Upload an Excel (.xlsx) or CSV (.csv) workbook to amend existing policies.
    """
    file = forms.FileField(
        label="Excel (.xlsx) or CSV (.csv) File",
        widget=forms.FileInput(attrs={"accept": ".xlsx,.csv"}),
        help_text="Upload a .xlsx or .csv file using the Policy Amendments template (Amendments sheet)."
    )

    def clean_file(self):
        uploaded = self.cleaned_data.get('file')
        name = (getattr(uploaded, 'name', '') or '').lower()
        if not name.endswith(('.xlsx', '.csv')):
            raise forms.ValidationError("Please upload a valid .xlsx Excel workbook or .csv file.")
        return uploaded


class LapsedReactivateUploadForm(CSVUploadForm):
    """
    Upload a CSV to reactivate lapsed policies.
    Expected headers: membership_number, optional arrears, new_start_date (YYYY-MM-DD).
    """
    csv_file = forms.FileField(
        label="CSV file",
        widget=forms.FileInput(attrs={"accept": ".csv"}),
        help_text=(
            "Upload a CSV with membership_number, optional "
            "arrears, and new_start_date (YYYY-MM-DD)."
        )
    )


class AgentOnboardingUploadForm(CSVUploadForm):
    """
    Upload a CSV to bulk-create agents.
    Expected headers:
      full_name, surname, id_number, passport_number,
      scheme_code, code, contact_number, commission_percentage
    """
    csv_file = forms.FileField(
        label="CSV file",
        widget=forms.FileInput(attrs={"accept": ".csv"}),
        help_text=(
            "Headers: full_name, surname, id_number, passport_number,"
            "scheme_code, code, contact_number, commission_percentage"
        )
    )
