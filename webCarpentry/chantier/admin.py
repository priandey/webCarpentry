from django import forms
from django.contrib import admin, messages
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .importer import COVER_MARKER, ImportArchiveError, import_archive
from .models import Chantier, Picture


class PictureInLine(admin.StackedInline):
    model = Picture
    fields = ['is_main', 'picture', 'description']
    extra = 4


class BulkImportForm(forms.Form):
    archive = forms.FileField(label="Archive (.zip)")

    def clean_archive(self):
        f = self.cleaned_data['archive']
        if not f.name.lower().endswith('.zip'):
            raise forms.ValidationError("Le fichier doit être une archive .zip.")
        return f


class ChantierAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Informations du chantier",    {'fields': ['name', 'description', 'date_of_work']}),
    ]
    inlines = [PictureInLine]
    change_list_template = 'admin/chantier/chantier/change_list.html'

    def get_urls(self):
        custom = [
            path('bulk-import/', self.admin_site.admin_view(self.bulk_import_view), name='chantier_chantier_bulk_import'),
        ]
        return custom + super().get_urls()

    def bulk_import_view(self, request):
        results = None
        if request.method == 'POST':
            form = BulkImportForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    results = import_archive(form.cleaned_data['archive'])
                except ImportArchiveError as exc:
                    form.add_error('archive', str(exc))
                else:
                    created = sum(1 for r in results if r.status == 'created')
                    self.message_user(request, f"{created} chantier(s) importé(s).", messages.SUCCESS)
        else:
            form = BulkImportForm()

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': "Import en masse de chantiers",
            'form': form,
            'results': results,
            'cover_marker': COVER_MARKER,
            'changelist_url': reverse('admin:chantier_chantier_changelist'),
        }
        return TemplateResponse(request, 'admin/chantier/chantier/bulk_import.html', context)


admin.site.register(Chantier, ChantierAdmin)
